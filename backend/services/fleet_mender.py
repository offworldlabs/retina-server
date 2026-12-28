"""Store and read what Mender knows about each device (core/fleet_mender.py).

A batch is `{"generated_at", "source", "devices": [...]}`. Each device is
taken on its own: one that cannot be stored is named in the reply and the
rest of the batch still lands, since a sender paging through a large fleet
should not lose a page to one bad entry. Only the devices a batch names are
touched.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.fleet_mender import FleetMenderDevice

#: The most devices one batch may carry. A sender with more sends more batches.
MAX_BATCH = 500
#: The most rows one read returns.
MAX_PAGE = 500
#: How far ahead of this server's clock a batch may be dated.
MAX_CLOCK_AHEAD = timedelta(seconds=300)
#: How many of a device's open deployments are kept.
MAX_OPEN_DEPLOYMENTS = 8


class _Model(BaseModel):
    # Keys this server does not know are passed over, so a newer sender can
    # send more than an older server stores.
    model_config = ConfigDict(extra="ignore")


class _Deployment(_Model):
    name: str | None = None
    artifact: str | None = None
    status: str | None = None
    finished_at: AwareDatetime | None = None
    reason: str | None = None


class _Device(_Model):
    mender_device_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    node_id: str | None = None
    status: str | None = None
    created_at: AwareDatetime | None = None
    last_checkin_at: AwareDatetime | None = None
    inventory_updated_at: AwareDatetime | None = None
    os_version: str | None = None
    retina_node: str | None = None
    artifact_name: str | None = None
    device_type: str | None = None
    mender_client: str | None = None
    kernel: str | None = None
    update_poll_s: Annotated[int, Field(ge=0, le=31_536_000)] | None = None
    inventory_poll_s: Annotated[int, Field(ge=0, le=31_536_000)] | None = None
    deployments_total: Annotated[int, Field(ge=0, le=1_000_000)] | None = None
    deployments_failed: Annotated[int, Field(ge=0, le=1_000_000)] | None = None
    last_deployment: _Deployment | None = None
    last_failure: _Deployment | None = None
    open_deployments: list[_Deployment] | None = None


class _Envelope(_Model):
    generated_at: AwareDatetime
    source: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    devices: list[Any]


#: Each stored text column and the most it holds.
_CAPS = {
    "node_id": 64,
    "status": 32,
    "os_version": 64,
    "retina_node": 64,
    "artifact_name": 256,
    "device_type": 128,
    "mender_client": 64,
    "kernel": 128,
}

#: The columns a read may be sorted by.
SORTABLE = (
    "node_id",
    "status",
    "os_version",
    "retina_node",
    "last_checkin_at",
    "inventory_updated_at",
    "created_at",
    "deployments_failed",
    "last_deployment_at",
    "last_failure_at",
    "reported_at",
)


def _cut(value: str | None, cap: int) -> str | None:
    value = (value or "").strip()
    return value[:cap] or None


#: What a device entry says of its deployments. An entry with none of these
#: keys says nothing of them, and the ones on file stand.
_DEPLOYMENT_KEYS = frozenset(
    {"deployments_total", "deployments_failed", "last_deployment", "last_failure", "open_deployments"}
)


def _values(device: _Device) -> dict[str, Any]:
    """Every column the entry sets. A value it leaves out is cleared, since
    the entry is the device as it now stands, except the deployments: a sender
    that could not finish reading them leaves them all out."""
    last, failure = device.last_deployment, device.last_failure
    values: dict[str, Any] = {name: _cut(getattr(device, name), cap) for name, cap in _CAPS.items()}
    for name in ("created_at", "last_checkin_at", "inventory_updated_at", "update_poll_s", "inventory_poll_s"):
        values[name] = getattr(device, name)
    if not device.model_fields_set & _DEPLOYMENT_KEYS:
        return values
    values.update(
        deployments_total=device.deployments_total,
        deployments_failed=device.deployments_failed,
        last_deployment_name=_cut(last.name, 256) if last else None,
        last_deployment_artifact=_cut(last.artifact, 256) if last else None,
        last_deployment_status=_cut(last.status, 32) if last else None,
        last_deployment_at=last.finished_at if last else None,
        last_failure_name=_cut(failure.name, 256) if failure else None,
        last_failure_artifact=_cut(failure.artifact, 256) if failure else None,
        last_failure_at=failure.finished_at if failure else None,
        last_failure_reason=_cut(failure.reason, 512) if failure else None,
        open_deployments=(
            [
                {"name": _cut(d.name, 256), "artifact": _cut(d.artifact, 256), "status": _cut(d.status, 32)}
                for d in device.open_deployments[:MAX_OPEN_DEPLOYMENTS]
            ]
            if device.open_deployments is not None
            else None
        ),
    )
    return values


def _why(error: ValidationError) -> str:
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else first["msg"]


async def store(session: AsyncSession, document: Any, now: datetime) -> dict[str, Any]:
    """Store one batch and return what became of it. The caller commits.

    Returns ``{"stored", "unchanged", "rejected": [{"index", "mender_device_id",
    "reason"}]}``: unchanged are the devices the server already holds a later
    reading of. Raises ValueError for a batch that is not one, or one that
    collided with another request storing the same new device, with nothing
    stored either way.
    """
    try:
        envelope = _Envelope.model_validate(document)
    except ValidationError as error:
        raise ValueError(_why(error)) from error
    if len(envelope.devices) > MAX_BATCH:
        raise ValueError(f"a batch carries at most {MAX_BATCH} devices")
    generated_at = envelope.generated_at.astimezone(UTC)
    if generated_at > now + MAX_CLOCK_AHEAD:
        raise ValueError("generated_at is ahead of the server's clock")

    rejected: list[dict[str, Any]] = []
    devices: dict[str, _Device] = {}
    for index, entry in enumerate(envelope.devices):
        try:
            device = _Device.model_validate(entry)
        except ValidationError as error:
            named = entry.get("mender_device_id") if isinstance(entry, dict) else None
            rejected.append(
                {
                    "index": index,
                    "mender_device_id": named if isinstance(named, str) else None,
                    "reason": _why(error),
                }
            )
            continue
        if device.mender_device_id in devices:
            rejected.append(
                {"index": index, "mender_device_id": device.mender_device_id, "reason": "repeated in the batch"}
            )
            continue
        devices[device.mender_device_id] = device

    held = {
        row.mender_device_id: row
        for row in await session.scalars(
            select(FleetMenderDevice).where(FleetMenderDevice.mender_device_id.in_(devices))
        )
    }
    stored = unchanged = 0
    for device_id, device in devices.items():
        row = held.get(device_id)
        if row is not None and row.generated_at > generated_at:
            unchanged += 1
            continue
        if row is None:
            row = FleetMenderDevice(mender_device_id=device_id)
            session.add(row)
        for name, value in _values(device).items():
            setattr(row, name, value)
        row.generated_at = generated_at
        row.reported_at = now
        row.source = envelope.source
        stored += 1
    try:
        # Written here, not left to the caller's commit, so that a batch which
        # cannot be stored fails as one, before the caller does anything else
        # on the strength of it.
        await session.flush()
    except IntegrityError as error:
        # Two requests carrying the same new device at the same moment: each
        # read before the other wrote, and the second insert is refused.
        await session.rollback()
        raise ValueError(
            "another request stored some of these devices at the same moment: send the batch again"
        ) from error
    return {"stored": stored, "unchanged": unchanged, "rejected": rejected}


def _iso(when: datetime | None) -> str | None:
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z") if when else None


def _shown(row: FleetMenderDevice) -> dict[str, Any]:
    return {
        column.name: _iso(value) if isinstance(value := getattr(row, column.name), datetime) else value
        for column in FleetMenderDevice.__table__.columns
    }


async def page(
    session: AsyncSession,
    *,
    limit: int = MAX_PAGE,
    offset: int = 0,
    sort: str = "node_id",
    descending: bool = False,
) -> dict[str, Any]:
    """One page of devices in the order asked for, with how many there are.

    Sorted in the database, so the first page of a large fleet is its true
    highest or lowest. A device with no value for the column sorts last either
    way. Raises ValueError for a column that cannot be sorted by.
    """
    if sort not in SORTABLE:
        raise ValueError(f"sort must be one of {', '.join(SORTABLE)}")
    column = getattr(FleetMenderDevice, sort)
    order = column.desc() if descending else column.asc()
    rows = await session.scalars(
        select(FleetMenderDevice)
        .order_by(column.is_(None), order, FleetMenderDevice.mender_device_id)
        .limit(max(1, min(limit, MAX_PAGE)))
        .offset(max(0, offset))
    )
    total, latest = (
        await session.execute(
            select(func.count(), func.max(FleetMenderDevice.reported_at)).select_from(FleetMenderDevice)
        )
    ).one()
    return {"total": total, "reported_at": _iso(latest), "devices": [_shown(row) for row in rows]}
