"""Who wants anomaly alerts and from where: an account's choice, the live
location its app sends, the accounts the alert watcher can tell about an
object, and the alerts an account was sent. The tables are
core/anomaly_alerts.py's; routes/anomaly_alerts.py answers the account.

An account with alerts off has no stored coordinates and no alert rows.
Turning them off clears its fixed location and deletes its live location and
its alerts in the same transaction, and a live location is only ever written
by a statement that finds alerts on, so a location sent while they are being
turned off is either deleted by that change or never written.

An alert row never keeps what it took from a place the account has left:
whatever deletes the account's live location (a writer below, or a session's
end by its cascade) clears its alerts' path and look angles, and whatever moves
it, or changes its fixed location or mode, clears their look angles, in the
same statement, by the triggers of core/anomaly_alerts.py. One not yet sent then
waits for a sighting from where the account is now; its status is the
watcher's to change.

Every write here carries the account's coordinates in its parameters, and a
database error's text quotes them: a failure is raised as NotStored, which
quotes the driver's message alone. Nothing here logs.
"""

import enum
import math
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Float, Result, Select, String, delete, exists, literal, select, union_all, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from core.anomaly_alerts import AnomalyAlert, AnomalyAlertLocation, AnomalyAlertSetting
from core.push import PushToken
from core.rate_counters import RateCounter
from core.timestamps import UTCDateTime
from core.users import User, UserSession, async_session_maker
from services.anomaly_alert_config import live_stale_s, max_range_km
from services.node_rate_limits import _counter_key, _spend


class Refused(ValueError):
    """A change the rules refuse. Its text is the answer's detail, and quotes no
    value the account sent."""


class NotStored(RuntimeError):
    """The database would not take the write just now. Its text never quotes
    the statements' parameters."""


class AccountGone(LookupError):
    """The account, or the session writing for it, has gone since the request
    was resolved."""


class Keep(enum.Enum):
    """A setting the change leaves as it is stored."""

    KEEP = enum.auto()


KEEP = Keep.KEEP


class LocationOutcome(enum.Enum):
    """What became of a live location sent for an account."""

    #: Stored, or older than the one already stored, which stays.
    STORED = "stored"
    #: Not stored: the account has alerts off.
    OFF = "off"
    #: Not stored: the account's alerts are from its fixed location.
    FIXED = "fixed"
    #: Not stored: the session that sent it, or the account, has gone.
    GONE = "gone"


@dataclass(frozen=True)
class AlertSettings:
    """An account's choice, and when its stored live location was taken."""

    enabled: bool
    mode: str
    fixed_lat: float | None
    fixed_lon: float | None
    max_distance_km: float | None
    live_location_at: datetime | None


#: An account that has never chosen: alerts off, from its live location.
_DEFAULT = AlertSettings(False, "live", None, None, None, None)


@dataclass(frozen=True)
class Subscriber:
    """An account the watcher may alert, where it is, and how far away an object
    may be for it to hear of it, in metres."""

    user_id: str
    lat: float
    lon: float
    max_range_m: float


@asynccontextmanager
async def _transaction() -> AsyncIterator[AsyncSession]:
    """A transaction whose database failure is raised without its parameters."""
    try:
        async with async_session_maker() as db, db.begin():
            yield db
    except IntegrityError:
        # A foreign key: the account or the session the row names has gone.
        raise AccountGone from None
    except SQLAlchemyError as error:
        cause = getattr(error, "orig", None) or type(error).__name__
        raise NotStored(f"Could not write anomaly alert data: {cause}") from None


def _written(result: Result[Any]) -> int:
    """How many rows a write wrote."""
    return cast(CursorResult, result).rowcount


async def _read(db: AsyncSession, user_id: str) -> AlertSettings:
    row = (
        await db.execute(
            select(
                AnomalyAlertSetting.enabled,
                AnomalyAlertSetting.mode,
                AnomalyAlertSetting.fixed_lat,
                AnomalyAlertSetting.fixed_lon,
                AnomalyAlertSetting.max_distance_km,
                AnomalyAlertLocation.observed_at,
            )
            .outerjoin(AnomalyAlertLocation, AnomalyAlertLocation.user_id == AnomalyAlertSetting.user_id)
            .where(AnomalyAlertSetting.user_id == user_id)
        )
    ).first()
    return _DEFAULT if row is None else AlertSettings(*row)


async def _forget(db: AsyncSession, user_id: str) -> None:
    """Delete the account's live location and its alerts."""
    for model in (AnomalyAlertLocation, AnomalyAlert):
        await db.execute(delete(model).where(model.user_id == user_id))


async def settings(user_id: str) -> AlertSettings:
    """The account's choice, alerts off for one that has never made one."""
    async with async_session_maker() as db:
        return await _read(db, user_id)


async def change_settings(
    user_id: str,
    *,
    now: datetime,
    enabled: bool | None = None,
    mode: str | None = None,
    fixed_location: tuple[float, float] | None | Keep = KEEP,
    max_distance_km: float | None | Keep = KEEP,
) -> AlertSettings:
    """Apply the settings given over the stored ones, and answer them as they now stand.

    None leaves `enabled` and `mode` as they are; KEEP leaves the other two,
    which None clears. Raises Refused, having stored nothing, for a distance
    outside (0, max_range_km()] or alerts on from a fixed location there is
    none of. Turning alerts off always succeeds: it clears the fixed location,
    one sent with it included, and deletes the live location and the alerts.
    Alerts from a fixed location delete the live one, which nothing reads then.

    Nothing is written when nothing is given. AccountGone when the account has
    gone, NotStored when the database fails otherwise.
    """
    if enabled is None and mode is None and fixed_location is KEEP and max_distance_km is KEEP:
        return await settings(user_id)
    # A negated range, which NaN fails as well.
    if not (max_distance_km is KEEP or max_distance_km is None or 0 < max_distance_km <= max_range_km()):
        raise Refused("max_distance_km is beyond what this server alerts on")
    async with _transaction() as db:
        # Written first, so the write lock is held from the start and the row
        # read next is the one this change writes over. A transaction that read
        # first would fail outright when another writer committed in between.
        await db.execute(
            sqlite_insert(AnomalyAlertSetting).values(user_id=user_id, updated_at=now).on_conflict_do_nothing()
        )
        stored = await _read(db, user_id)
        on = stored.enabled if enabled is None else enabled
        chosen = mode or stored.mode
        lat, lon = (stored.fixed_lat, stored.fixed_lon) if fixed_location is KEEP else fixed_location or (None, None)
        distance = stored.max_distance_km if max_distance_km is KEEP else max_distance_km
        if on and chosen == "fixed" and lat is None:
            raise Refused("Alerts from a fixed location need a fixed location")
        if not on:
            lat = lon = None
            await _forget(db, user_id)
        elif chosen == "fixed":
            await db.execute(delete(AnomalyAlertLocation).where(AnomalyAlertLocation.user_id == user_id))
        await db.execute(
            update(AnomalyAlertSetting)
            .where(AnomalyAlertSetting.user_id == user_id)
            .values(enabled=on, mode=chosen, fixed_lat=lat, fixed_lon=lon, max_distance_km=distance, updated_at=now)
        )
        return await _read(db, user_id)


async def withdraw(user_id: str, *, now: datetime) -> AlertSettings:
    """Turn the account's alerts off as change_settings does, and answer its
    settings. An account without settings has nothing to withdraw, and nothing
    is written for it.

    For a server with alerts switched off, which stores nothing else: whatever
    an account left before the switch can still be taken back.
    """
    async with _transaction() as db:
        cleared = await db.execute(
            update(AnomalyAlertSetting)
            .where(AnomalyAlertSetting.user_id == user_id)
            .values(enabled=False, fixed_lat=None, fixed_lon=None, updated_at=now)
        )
        if _written(cleared):
            await _forget(db, user_id)
        return await _read(db, user_id)


async def store_live_location(
    user_id: str,
    session_id: str,
    lat: float,
    lon: float,
    accuracy_m: float,
    observed_at: datetime,
    *,
    now: datetime,
) -> LocationOutcome:
    """Store the account's live location, sent by `session_id`, as its only one,
    while it has alerts on from its live location.

    The fix counts as taken no later than `now`, so a device clock running
    ahead cannot keep it fresh. One older than the fix already stored leaves
    that one in place and still answers STORED. A fix from another session of
    the account replaces the stored one, and is bound to the session sending it.

    One statement checks the settings and writes, so it cannot interleave with
    alerts being turned off. NotStored when the database fails.
    """
    taken = min(observed_at, now)
    wanted = select(
        AnomalyAlertSetting.user_id,
        literal(session_id, String()),
        literal(lat, Float()),
        literal(lon, Float()),
        literal(accuracy_m, Float()),
        literal(taken, UTCDateTime()),
        literal(now, UTCDateTime()),
    ).where(
        AnomalyAlertSetting.user_id == user_id,
        AnomalyAlertSetting.enabled.is_(True),
        AnomalyAlertSetting.mode == "live",
    )
    columns = ("session_id", "lat", "lon", "accuracy_m", "observed_at", "received_at")
    write = sqlite_insert(AnomalyAlertLocation).from_select(["user_id", *columns], wanted)
    write = write.on_conflict_do_update(
        index_elements=[AnomalyAlertLocation.user_id],
        set_={name: write.excluded[name] for name in columns},
        where=write.excluded.observed_at >= AnomalyAlertLocation.observed_at,
    )
    try:
        async with _transaction() as db:
            if _written(await db.execute(write)):
                return LocationOutcome.STORED
            # Read after the write, under the lock it took: why nothing was written.
            stored = await _read(db, user_id)
    except AccountGone:
        return LocationOutcome.GONE
    if not stored.enabled:
        return LocationOutcome.OFF
    return LocationOutcome.FIXED if stored.mode == "fixed" else LocationOutcome.STORED


async def prune_stale_locations(now: datetime) -> int:
    """Delete every live location older than live_stale_s(), and answer how many."""
    stale = AnomalyAlertLocation.observed_at <= now - timedelta(seconds=live_stale_s())
    async with _transaction() as db:
        return _written(await db.execute(delete(AnomalyAlertLocation).where(stale)))


def _reachable(user_id: Any, now: datetime) -> Any:
    """The account has an active row and a push token on an unexpired session."""
    session = aliased(UserSession)
    token = exists().where(PushToken.user_id == user_id, session.id == PushToken.session_id, session.expires_at > now)
    active = exists().where(User.id == user_id, User.is_active.is_(True))
    return active & token


def _usable(now: datetime) -> tuple[Select[Any], Select[Any]]:
    """Every account with alerts on and a usable location, as rows of (user_id,
    lat, lon, max_distance_km): one query for those alerted at their fixed
    location, one for those at a live location fresher than live_stale_s() whose
    session has not expired. Both readers narrow these two, so the watcher and
    the account itself always agree on where the account is."""
    fresh = now - timedelta(seconds=live_stale_s())
    sent_by = aliased(UserSession)
    fixed = select(
        AnomalyAlertSetting.user_id,
        AnomalyAlertSetting.fixed_lat,
        AnomalyAlertSetting.fixed_lon,
        AnomalyAlertSetting.max_distance_km,
    ).where(AnomalyAlertSetting.enabled.is_(True), AnomalyAlertSetting.mode == "fixed")
    live = (
        select(
            AnomalyAlertLocation.user_id,
            AnomalyAlertLocation.lat,
            AnomalyAlertLocation.lon,
            AnomalyAlertSetting.max_distance_km,
        )
        .join(AnomalyAlertSetting, AnomalyAlertSetting.user_id == AnomalyAlertLocation.user_id)
        .join(sent_by, sent_by.id == AnomalyAlertLocation.session_id)
        .where(
            AnomalyAlertLocation.observed_at > fresh,
            sent_by.expires_at > now,
            AnomalyAlertSetting.enabled.is_(True),
            AnomalyAlertSetting.mode == "live",
        )
    )
    return fixed, live


def _subscriber(user_id: str, lat: float, lon: float, distance_km: float | None) -> Subscriber:
    """The account at that place, within its own distance or the deployment's
    maximum, whichever is nearer."""
    limit_km = max_range_km()
    return Subscriber(user_id, lat, lon, min(distance_km or limit_km, limit_km) * 1000)


async def candidates(boxes: Sequence[tuple[float, float, float, float]], *, now: datetime) -> list[Subscriber]:
    """The accounts with alerts on and a usable location inside any of `boxes`,
    each once, that a push can reach.

    A box is (min_lat, max_lat, min_lon, max_lon) in degrees, edges included,
    with min_lon <= max_lon: the caller splits a box that crosses the
    antimeridian in two. A usable location is the fixed one, or a live one
    fresher than live_stale_s() whose session has not expired. A latitude range
    on an index per box, so the watcher's few boxes never read every account.
    """
    if not boxes:
        return []
    fixed, live = _usable(now)
    parts = []
    for min_lat, max_lat, min_lon, max_lon in boxes:
        parts.append(
            fixed.where(
                AnomalyAlertSetting.fixed_lat.between(min_lat, max_lat),
                AnomalyAlertSetting.fixed_lon.between(min_lon, max_lon),
                _reachable(AnomalyAlertSetting.user_id, now),
            )
        )
        parts.append(
            live.where(
                AnomalyAlertLocation.lat.between(min_lat, max_lat),
                AnomalyAlertLocation.lon.between(min_lon, max_lon),
                _reachable(AnomalyAlertLocation.user_id, now),
            )
        )
    async with async_session_maker() as db:
        rows = (await db.execute(union_all(*parts))).all()
    found = {row.user_id: _subscriber(*row) for row in rows}
    return [found[user_id] for user_id in sorted(found)]


async def usable_location(user_id: str, *, now: datetime) -> Subscriber | None:
    """Where the account is for its alerts, by the rules candidates() reads,
    or None while it has alerts off or no usable location.

    For the account itself, so neither a push token nor a box decides it.
    """
    fixed, live = _usable(now)
    mine = union_all(
        fixed.where(AnomalyAlertSetting.user_id == user_id), live.where(AnomalyAlertLocation.user_id == user_id)
    )
    async with async_session_maker() as db:
        row = (await db.execute(mine)).first()
    return None if row is None else _subscriber(*row)


@dataclass(frozen=True)
class SentAlert:
    """An alert an account was sent: about which object, when, and the path it
    was predicted on, as the watcher stored it (JSON)."""

    object_id: str
    created_at: datetime
    path_json: str


async def sent_alert(user_id: str, alert_id: str) -> SentAlert | None:
    """The account's alert with that id, or None: there is none, it is another
    account's, or its path has been cleared (core/anomaly_alerts.py), which all
    read the same."""
    async with async_session_maker() as db:
        row = (
            await db.execute(
                select(AnomalyAlert.object_id, AnomalyAlert.created_at, AnomalyAlert.path_json).where(
                    AnomalyAlert.id == alert_id, AnomalyAlert.user_id == user_id, AnomalyAlert.path_json.is_not(None)
                )
            )
        ).first()
    return None if row is None else SentAlert(*row)


async def purge_inactive_data() -> tuple[int, int]:
    """Delete every live location and every alert, in one transaction, and
    answer how many of each: (locations, alerts).

    Called once at startup while alerts are switched off for the deployment:
    nothing can use them then, and with no watcher to prune them they would
    otherwise wait for their session's, or their account's, end. Settings stay,
    fixed locations included, so an account can still turn its alerts off and
    clear them. NotStored when the database fails.
    """
    async with _transaction() as db:
        locations = _written(await db.execute(delete(AnomalyAlertLocation)))
        alerts = _written(await db.execute(delete(AnomalyAlert)))
    return locations, alerts


async def admit(scope: str, user_id: str, limits: Sequence[tuple[int, int]]) -> int | None:
    """Spend one request of the account's under `scope`, or answer the wait in
    whole seconds.

    services/node_rate_limits.py's counters, spent as services/account_email.py
    spends them: every limit in one transaction, committed only when each had
    room, so a refused request spends nothing.
    """
    now = time.time()
    key = _counter_key(scope, user_id)
    async with async_session_maker() as session:
        try:
            for limit, window_s in limits:
                count, window_start = (await session.execute(_spend(key, window_s, now))).one()
                if count > limit:
                    await session.rollback()
                    return max(1, math.ceil(window_start + window_s - now))
            await session.execute(delete(RateCounter).where(RateCounter.expires_at < now))
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    return None
