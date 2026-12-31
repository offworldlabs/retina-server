"""An owner registering a stock blah2 radar from a signed-in session, or moving
one to a new address; an administrator connecting one to an email address, or
taking that back; and what follows once any of them commits.

Whether a registration may happen, and what it records: the probe of what the
owner typed, the check that the radar still declares what the owner confirmed,
and the limits on how often a caller may make our server probe a host of its
choosing. services/polled_radars.py writes the rows.

Nothing is held between the owner's probe and their submit. The submit probes
again, so the rows hold what the radar declared at the moment they were written,
and a radar whose declaration moved in between is shown to the owner again
rather than registered on a look it no longer matches. A move to a new address
is the same probe, submit and limits, since it too sends our server to a host
of the caller's choosing.
"""

import dataclasses
import logging
import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import YAGI_MAX_RANGE_KM
from core import secrets
from core.nodes import Node, NodeClaim, NodeEvent, PolledRadar
from core.users import _account_at, accounts_by_id, get_or_create_admin_account, normalise_email
from services import blah2_poller, node_pipeline, node_retirement, publication
from services.blah2_probe import CONFIG_MAX_BYTES, CONFIG_PATH, Blah2Probe, Site, probe_blah2
from services.node_claim_store import read_owner
from services.node_config import ConfigInvalid
from services.node_rate_limits import polled_probe_limiter
from services.polled_endpoint import (
    AddressPolicy,
    EndpointRefused,
    PolledEndpoint,
    Resolver,
    parse_endpoint,
    pinned_client,
    resolve_host,
)
from services.polled_radars import (
    EndpointAlreadyRegistered,
    EpochChanged,
    PolledRegistration,
    RadarGeometry,
    create_polled_radar,
    probed_config,
    retire_polled_radar,
    set_polled_radar_address,
)

logger = logging.getLogger(__name__)

ENABLED_ENV = "POLLED_RADAR_REGISTRATION_ENABLED"

MAX_RADARS_PER_ACCOUNT = 10
MAX_PROBES_IN_FLIGHT = 4
BUSY_RETRY_AFTER_S = 5

# What stock blah2 leaves out, as the fleet's own nodes default it (retina-node
# config/default.yml), and the server's own range for a Yagi.
REGISTRATION_BASE: dict[str, Any] = {
    "fs_hz": 2_000_000.0,
    "cpi_s": 0.5,
    "delay_tolerance_us": 2.0,
    "doppler_tolerance_hz": 5.0,
    "max_range_km": YAGI_MAX_RANGE_KM,
    "beam_width_deg": None,
    "beam_azimuth_deg": None,
    "tx_callsign": None,
}

# Read at call time, so a test can point the probe at a stub on loopback.
resolver: Resolver = resolve_host
policy: AddressPolicy | None = None

# Probes running now, across every caller. Checked and counted with no await in
# between, so on the one event loop it needs no lock.
_in_flight = 0


def enabled() -> bool:
    """Whether this deployment takes registrations. Exactly `1`, nothing else."""
    return os.environ.get(ENABLED_ENV, "") == "1"


class RegistrationRefused(Exception):
    """A registration turned away, with a message fit for the owner."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retry_after_s: int | None = None,
        probe: "Probed | None" = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s
        self.probe = probe


@dataclass(frozen=True)
class Probed:
    endpoint: PolledEndpoint
    radar: Blah2Probe
    # validate_config's shape, altitudes in feet.
    config: dict[str, Any]
    # Credentials were given and the radar refused a read without them.
    protected: bool

    def public(self) -> dict[str, Any]:
        """What the owner is shown. Never the credentials."""
        host = f"[{self.endpoint.host}]" if ":" in self.endpoint.host else self.endpoint.host
        return {
            "address": f"{self.endpoint.scheme}://{host}:{self.endpoint.port}",
            "rx": _site(self.radar.rx),
            "tx": _site(self.radar.tx),
            "fc_hz": self.radar.fc_hz,
            # As registered: blah2's own values, or the defaults where it gave none.
            "fs_hz": self.config["fs_hz"],
            "cpi_s": self.config["cpi_s"],
            "fingerprint": self.radar.config_fingerprint,
            "protected": self.protected,
        }


def _site(site: Site) -> dict[str, Any]:
    return {"latitude": site.latitude, "longitude": site.longitude, "altitude_m": site.altitude_m, "name": site.name}


def _unprocessable(exc: EndpointRefused) -> RegistrationRefused:
    return RegistrationRefused(422, str(exc.code), exc.message)


def _registered() -> RegistrationRefused:
    return RegistrationRefused(409, "endpoint_registered", "This radar is already registered.")


def _changed(probed: "Probed") -> RegistrationRefused:
    return RegistrationRefused(
        409,
        "config_changed",
        "The radar's configuration has changed since you checked it. Confirm what it declares now.",
        probe=probed,
    )


async def _answers_without_credentials(endpoint: PolledEndpoint) -> bool:
    bare = dataclasses.replace(endpoint, auth_user=None, auth_secret=None)
    try:
        async with pinned_client(bare, resolver=resolver, policy=policy) as client:
            await client.get(CONFIG_PATH, max_bytes=CONFIG_MAX_BYTES)
    except EndpointRefused:
        # Refused, or not answering at all: nothing seen open.
        return False
    return True


async def probe(session: AsyncSession, raw: str, user_id: str, *, replacing: str | None = None) -> Probed:
    """Probe what the owner typed and report what the radar declares, or raise
    RegistrationRefused. Saves nothing.

    Every refusal that needs no request is made before one is sent, and all but
    the registered-address check before the owner's allowance is spent. The
    address of the radar `replacing` names is not taken from it.
    """
    global _in_flight
    try:
        endpoint = parse_endpoint(raw)
    except EndpointRefused as exc:
        raise _unprocessable(exc) from None
    if endpoint.auth_secret is not None:
        try:
            secrets.require_key()
        except secrets.SecretKeyUnavailable:
            raise RegistrationRefused(
                503,
                "credentials_unavailable",
                "This server cannot store a radar password yet. Register without one, or try again later.",
            ) from None
    if _in_flight >= MAX_PROBES_IN_FLIGHT:
        raise RegistrationRefused(
            429, "busy", "The server is checking other radars. Try again shortly.", retry_after_s=BUSY_RETRY_AFTER_S
        )
    # Taken with no await since the check above, and held until the probe ends.
    _in_flight += 1
    try:
        refusal = polled_probe_limiter.admit(user_id)
        if refusal is not None:
            raise RegistrationRefused(
                429,
                "rate_limited",
                "You have checked radars too often. Try again later.",
                retry_after_s=refusal.retry_after_s,
            )
        # After the allowance is spent: the answer says whether an address is a
        # registered radar, so asking is metered like a probe.
        taken = select(PolledRadar.node_id).where(PolledRadar.endpoint_key == endpoint.endpoint_key)
        if replacing is not None:
            taken = taken.where(PolledRadar.node_id != replacing)
        if await session.scalar(taken) is not None:
            raise _registered()
        radar = await probe_blah2(endpoint, resolver=resolver, policy=policy)
        protected = endpoint.auth_user is not None and not await _answers_without_credentials(endpoint)
    except EndpointRefused as exc:
        raise _unprocessable(exc) from None
    finally:
        _in_flight -= 1

    try:
        config = probed_config(radar.config, REGISTRATION_BASE)
    except ConfigInvalid as exc:
        raise RegistrationRefused(
            422,
            "config_invalid",
            f"The radar's configuration holds a value the network cannot use ({exc.field}: {exc.reason}); "
            "correct it in blah2's config.",
        ) from None
    return Probed(endpoint=endpoint, radar=radar, config=config, protected=protected)


async def register(
    session: AsyncSession, *, raw: str, fingerprint: str, publication: str, user: dict
) -> PolledRegistration:
    """Probe again and write the radar's rows under `user`, or raise
    RegistrationRefused. The caller commits.

    `fingerprint` is the declaration the owner confirmed. A radar declaring
    anything else now is refused with what it declares, for the owner to look
    at again.
    """
    owned = await session.scalar(
        select(func.count())
        .select_from(PolledRadar)
        .join(NodeClaim, NodeClaim.node_id == PolledRadar.node_id)
        .where(NodeClaim.user_id == user["id"])
    )
    if owned >= MAX_RADARS_PER_ACCOUNT:
        raise RegistrationRefused(
            403, "radar_limit", f"An account can register at most {MAX_RADARS_PER_ACCOUNT} radars."
        )
    probed = await probe(session, raw, user["id"])
    if probed.radar.config_fingerprint != fingerprint:
        raise _changed(probed)
    return await _write(
        session,
        probed,
        owner_id=user["id"],
        owner_email=user["email"],
        publication=publication,
        claim_verified=True,
        actor=user["id"],
    )


async def _write(
    session: AsyncSession,
    probed: Probed,
    *,
    owner_id: str,
    owner_email: str,
    publication: str,
    claim_verified: bool,
    actor: str,
) -> PolledRegistration:
    """Write the radar's rows as `probed` found it, under its owner, and record
    who registered it. The caller commits."""
    radar, endpoint, config = probed.radar, probed.endpoint, probed.config
    try:
        registration = await create_polled_radar(
            session,
            owner_user_id=owner_id,
            owner_email=owner_email,
            endpoint_raw=endpoint.raw,
            scheme=endpoint.scheme,
            host=endpoint.host,
            port=endpoint.port,
            endpoint_key=endpoint.endpoint_key,
            auth_user=endpoint.auth_user,
            auth_secret=endpoint.auth_secret,
            geometry=RadarGeometry(
                rx_lat=radar.rx.latitude,
                rx_lon=radar.rx.longitude,
                rx_alt_m=radar.rx.altitude_m,
                tx_lat=radar.tx.latitude,
                tx_lon=radar.tx.longitude,
                tx_alt_m=radar.tx.altitude_m,
            ),
            fc_hz=config["fc_hz"],
            fs_hz=config["fs_hz"],
            max_range_km=config["max_range_km"],
            cpi_s=config["cpi_s"],
            delay_tolerance_us=config["delay_tolerance_us"],
            doppler_tolerance_hz=config["doppler_tolerance_hz"],
            config_fingerprint=radar.config_fingerprint,
            resolved_ip=radar.address,
            publication=publication,
            licence_version=None,
            unprotected=not probed.protected,
            claim_verified=claim_verified,
        )
    except EndpointAlreadyRegistered:
        raise _registered() from None
    session.add(NodeEvent(node_id=registration.node.node_id, kind="registered", epoch=1, actor=actor))
    await session.flush()
    return registration


async def _owned(session: AsyncSession, node_id: str, user_id: str) -> PolledRadar:
    """The caller's polled radar. Somebody else's answers as one that does not
    exist: an id that resolves is already a hint about where a radar is."""
    radar = await session.get(PolledRadar, node_id) if await read_owner(session, node_id) == user_id else None
    if radar is None:
        raise RegistrationRefused(404, "not_found", "Radar not found.")
    return radar


async def probe_new_address(session: AsyncSession, node_id: str, raw: str, user_id: str) -> Probed:
    """What the owner's radar declares at a new address, for them to confirm. Saves nothing."""
    await _owned(session, node_id, user_id)
    return await probe(session, raw, user_id, replacing=node_id)


async def change_address(session: AsyncSession, node_id: str, *, raw: str, fingerprint: str, user: dict) -> PolledRadar:
    """Probe the owner's radar at `raw` again and move it there, or raise
    RegistrationRefused. The caller commits.

    A radar declaring anything but `fingerprint` is refused as register refuses
    it. Another host or port starts a new epoch on probation; see
    set_polled_radar_address.
    """
    radar = await _owned(session, node_id, user["id"])
    probed = await probe(session, raw, user["id"], replacing=node_id)
    if probed.radar.config_fingerprint != fingerprint:
        raise _changed(probed)
    try:
        await set_polled_radar_address(
            session, radar, probed.radar, unprotected=not probed.protected, changed_by=user["id"]
        )
    except EndpointAlreadyRegistered:
        raise _registered() from None
    except EpochChanged:
        # The config poll started an epoch while the probe ran, so what the
        # owner confirmed was checked against a declaration no longer held.
        raise _changed(probed) from None
    await session.refresh(radar)
    return radar


# ── An administrator connecting a radar ──────────────────────────────────────


@dataclass(frozen=True)
class Connection:
    registration: PolledRegistration
    # The address the account is keyed on, and whether the account was made for it.
    email: str
    created: bool


def _polling() -> None:
    if not blah2_poller.enabled():
        raise RegistrationRefused(
            409, "polling_off", "This server does not poll radars, so one connected here would never be heard."
        )


def _actor(admin: dict) -> str:
    return f"admin:{admin['email']}"


async def check_connection(session: AsyncSession, raw: str, email: str, admin: dict) -> tuple[Probed, dict]:
    """What the radar at `raw` declares, and whether `email` has an account yet,
    for the administrator to confirm by eye. Saves nothing.

    The account is the one connect would put the radar on, named by the address
    it has: found as connecting finds it, whatever case an older account was
    stored in, and through an address the account has retired.

    The probe draws on the administrator's own allowance: the account they name
    has not asked for anything.
    """
    _polling()
    email = normalise_email(email)
    account = await _account_at(session, email)
    probed = await probe(session, raw, admin["id"])
    if account is None:
        return probed, {"email": email, "exists": False}
    return probed, {"email": account.email, "exists": True}


async def connect(
    session: AsyncSession, *, raw: str, fingerprint: str, publication: str, email: str, admin: dict
) -> Connection:
    """Probe again and write the radar's rows under the account at `email`,
    made for it if there is none, or raise RegistrationRefused. The caller commits.

    Refused as register refuses, before any account is made. An account holds
    as many radars as administrators connect to it: the cap on registrations
    bounds what an owner can make our server poll, not what staff can.
    """
    _polling()
    probed = await probe(session, raw, admin["id"])
    if probed.radar.config_fingerprint != fingerprint:
        raise _changed(probed)
    # Its own session, committed before this one writes. An address taken in the
    # moment between leaves the account behind holding nothing, as an abandoned
    # sign-in would.
    account, created = await get_or_create_admin_account(email)
    registration = await _write(
        session,
        probed,
        owner_id=str(account.id),
        owner_email=account.email,
        publication=publication,
        claim_verified=False,
        actor=_actor(admin),
    )
    return Connection(registration=registration, email=account.email, created=created)


async def withdraw(session: AsyncSession, node_id: str, *, admin: dict) -> None:
    """Take back a radar connected to an address nobody has signed in with yet,
    and the account made for it if it now holds nothing, or raise
    RegistrationRefused. The caller commits.

    Once the owner has signed in the radar is theirs, to remove from their own
    page.
    """
    if await session.get(PolledRadar, node_id) is None:
        raise RegistrationRefused(404, "not_found", "Radar not found.")
    owner_id = await read_owner(session, node_id)
    account = (await accounts_by_id(session, [owner_id])).get(owner_id) if owner_id else None
    # An owner with no account row is an administrator's own Access identity.
    if account is None or account.is_verified:
        raise RegistrationRefused(409, "signed_in", "Its owner has signed in, so the radar is theirs to remove.")
    await retire_polled_radar(session, node_id, actor=_actor(admin))
    # Unverified, so made for a connection: nobody has used it.
    holds = await session.scalar(select(func.count()).select_from(NodeClaim).where(NodeClaim.user_id == owner_id))
    if holds == 0:
        await session.delete(account)
        await session.flush()


async def hand_over(session: AsyncSession, node: Node) -> None:
    """Once a registration commits: put the radar where a restart's priming would,
    and wake the poller.

    Primed at once so its owner's list and map show it before its first frame,
    which a stalled or unreachable radar never sends.
    """
    # After the commit, so a reader in between cannot cache the state before it.
    publication.invalidate()
    try:
        await node_pipeline.register_with_pipeline(session, node)
    except Exception:
        # Registered all the same: the poller hands it over on its first frame.
        logger.exception("polled radar %s: could not hand it to the pipeline", node.node_id)
    blah2_poller.refresh()


def let_go(node_id: str) -> None:
    """Once a removal commits: forget the radar in memory, and wake the poller.

    After the commit, so the poller's rejoin finds the node retired and files
    nothing more under it.
    """
    publication.invalidate()
    try:
        node_retirement.forget_node(node_id)
    except Exception:
        # Retired all the same: what forget_node left is in stale_node_ids()
        # for a retire-stale pass, and it has logged what that is.
        pass
    blah2_poller.refresh()
