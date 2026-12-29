"""The computer's side of linking a desktop to its owner: asking for a code,
polling for the answer, and registering with the approval it was given.

The owner's side is services/link_approval.py. The two meet in one row of
`node_link_requests` (core/node_links.py), and what either may do with an
account's desktops is decided in services/desktops.py.

Every transaction that writes starts with the write, so SQLite's write lock is
held before anything is read, and what is read stands until the commit. That is
what settles two registrations with one code, and a registration against an
unlink, a block or a deactivated account: the second finds what the first left.

The codes, their hashes, the machine's id and the caller's address are never
logged, and nothing that could be logged holds them.
"""

import logging
import math
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import Row, delete, func, select, update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from core import node_links, typed_codes
from core.node_ids import DESKTOP, add_with_minted_id
from core.node_links import APPROVED, PENDING, PENDING_S, POLL_INTERVAL_S, REGISTERED, NodeLinkRequest
from core.nodes import Desktop, Node, NodeClaim, NodeToken
from core.users import User, parse_account_id
from services import desktops, probation, publication
from services.client_source import ipv6_48
from services.desktop_trust import start_epoch
from services.desktops import MAX_DESKTOPS_PER_ACCOUNT, Held
from services.mail import link_to
from services.node_auth import mint_node_ref, mint_token, revoke_tokens
from services.node_claim_store import drop_challenge
from services.node_config import ConfigInvalid, validate_config
from services.node_config_store import upsert_config
from services.node_pipeline import register_with_pipeline
from services.node_rate_limits import FixedWindowCounters
from services.node_refusals import RATE_LIMITED_BODY

if TYPE_CHECKING:
    from routes.node_schemas import LinkAgreements

logger = logging.getLogger(__name__)

USER_CODE_LETTERS = 8
_USER_CODE_ATTEMPTS = 5

# Requests waiting for an answer at one time. An IPv6 source is a /64, and one
# customer can have 65,536 of those, so the /48 around it has a bound too, and no
# single network takes the codes of everybody else. The total only keeps the
# table to a few megabytes.
MAX_PENDING_PER_SOURCE = 5
MAX_PENDING_PER_IPV6_48 = 20
MAX_PENDING = 10_000

# (requests admitted, window in seconds) per source.
LINK_LIMITS: dict[str, tuple[int, int]] = {
    "start": (20, 3600),
    "poll": (120, 60),
    "register": (60, 3600),
}
# The sources of one IPv6 /48 get this many times as much between them.
_IPV6_48_FACTOR = 4
# The callers are anybody at all, so the bound is enforced as registration's is:
# with this many counted, one not seen before is refused until a window ends. The
# /48s are counted apart, to the same bound, and are never the first to reach it:
# each has a source of its own counted for as long.
MAX_LINK_SOURCES = 50_000

# A poll that came too soon adds this to the wait (RFC 8628, section 3.5).
_SLOW_DOWN_S = 5
# Every code that can be waiting at one time (MAX_PENDING), and room for those
# that ended without being asked about again. About 4 MB when full.
_MAX_PACED = 15_000

# After losing SQLite's lock to somebody else, which is over in a moment.
_BUSY_RETRY_AFTER_S = 5
# With MAX_PENDING waiting. Codes end all the time, so there may be room at once.
_FULL_RETRY_AFTER_S = 30
# Without HOST_APP, which comes back when somebody sets it.
_NO_PAGE_RETRY_AFTER_S = 300

# The contract's bound on Error.detail, which ErrorBody enforces.
_MAX_DETAIL = 512

# What a node's history calls each choice of its owner's (NodeEvent.kind).
_KINDS = {"new": "linked", "same": "linked_again", "replace": "replaced"}


class LinkRefused(Exception):
    """A call turned down, as the route sends it back. `detail` is a field's name."""

    def __init__(
        self, status_code: int, error: str, *, detail: str | None = None, retry_after_s: int | None = None
    ) -> None:
        super().__init__(error)
        self.status_code = status_code
        self.error = error
        self.detail = detail
        self.retry_after_s = retry_after_s


@dataclass(frozen=True, repr=False)
class Started:
    device_code: str
    # As a person reads it, with its dash.
    user_code: str
    page: str
    page_with_code: str


@dataclass(frozen=True)
class Standing:
    status: Literal["pending", "slow_down", "approved", "denied", "expired"]
    interval: int


@dataclass(frozen=True, repr=False)
class Registered:
    node_id: str
    node_ref: str
    token: str
    config_version: int


class _Pacing:
    """How long each waiting computer was last told to wait between two polls.

    In memory, since a poll writes nothing to the database: a restart forgets
    it, and the computers start again at POLL_INTERVAL_S. Bounded by letting go
    of the code that has been silent the longest.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._told: dict[str, tuple[float, int]] = {}

    def poll(self, device: str) -> Standing:
        """The answer to a poll of a request still waiting."""
        now = self._clock()
        with self._lock:
            # Taken out and put back, so the first is the longest silent.
            last, interval = self._told.pop(device, (None, POLL_INTERVAL_S))
            too_soon = last is not None and now - last < interval
            if too_soon:
                interval += _SLOW_DOWN_S
            elif len(self._told) >= _MAX_PACED:
                del self._told[next(iter(self._told))]
            self._told[device] = (now, interval)
        return Standing("slow_down" if too_soon else "pending", interval)

    def interval(self, device: str, *, ended: bool) -> int:
        """What this code was last told, let go of when it has ended."""
        with self._lock:
            told = self._told.pop(device, None) if ended else self._told.get(device)
        return POLL_INTERVAL_S if told is None else told[1]

    def reset(self) -> None:
        with self._lock:
            self._told.clear()


_pacing = _Pacing()
_sources = FixedWindowCounters(
    time.monotonic, MAX_LINK_SOURCES, refuse_when_full=True, label="node link rate limit map"
)
_ipv6_48s = FixedWindowCounters(
    time.monotonic, MAX_LINK_SOURCES, refuse_when_full=True, label="node link rate limit map of IPv6 /48s"
)


def _reset_for_tests() -> None:
    """Forget every pace and every allowance spent. Tests only."""
    _pacing.reset()
    _sources.reset()
    _ipv6_48s.reset()


def _spend(source: str, call: str) -> None:
    """Count one call of this source's, or refuse it.

    The /48 is asked first, so a call it is refused for takes no room among the
    sources, which one network could otherwise fill for everybody. A call its own
    source is refused for costs the /48 nothing, or one busy computer would shut
    its neighbours out.
    """
    limit, window_s = LINK_LIMITS[call]
    around = ipv6_48(source)
    if around is not None:
        wait_s = _ipv6_48s.admit([((around, call), _IPV6_48_FACTOR * limit, window_s)])
        if wait_s is not None:
            raise _rate_limited(wait_s)
    wait_s = _sources.admit([((source, call), limit, window_s)])
    if wait_s is not None:
        if around is not None:
            _ipv6_48s.give_back([(around, call)])
        raise _rate_limited(wait_s)


def _rate_limited(wait_s: float) -> LinkRefused:
    return LinkRefused(429, RATE_LIMITED_BODY["error"], retry_after_s=max(1, math.ceil(wait_s)))


def _crowded_out(source: str, wait_s: float) -> LinkRefused:
    """Refused a code because of the ones others have waiting. The start it spent
    is given back, its /48's too, or a computer that comes back each time it is
    told to would have none left once there is room."""
    _sources.give_back([(source, "start")])
    around = ipv6_48(source)
    if around is not None:
        _ipv6_48s.give_back([(around, "start")])
    return _rate_limited(wait_s)


def _invalid() -> LinkRefused:
    """One refusal for every way a code can be no good, so that it says nothing
    about which."""
    return LinkRefused(403, "link_invalid")


@asynccontextmanager
async def _transaction(session: AsyncSession) -> AsyncIterator[None]:
    """Commit what the block wrote, or none of it.

    Losing a race is a refusal to come back in a moment, not a fault: SQLite's
    lock held past the busy timeout, or a constraint hit, which the writes here
    can only do against somebody else's. Whatever else the database raises goes
    on without the statement's parameters, which are the codes' hashes.
    """
    try:
        yield
        await session.commit()
    except StatementError as exc:
        await session.rollback()
        exc.hide_parameters = True
        if not isinstance(exc, IntegrityError) and "database is locked" not in str(exc.orig):
            raise
        logger.warning("node_api: a link request was rolled back and has to be repeated: %s", exc.orig)
        raise LinkRefused(503, "unavailable", retry_after_s=_BUSY_RETRY_AFTER_S) from None
    except BaseException:
        await session.rollback()
        raise


async def start(
    session: AsyncSession, *, source: str, machine_id: str, device_type: str, app_version: str | None
) -> Started:
    """Record a computer asking to be linked, and mint its two codes."""
    _spend(source, "start")
    page = link_to("/link")
    if page is None:
        logger.error(
            "node_api: HOST_APP is not set, so no computer can be linked: there is no page to send its owner to"
        )
        raise LinkRefused(503, "unavailable", retry_after_s=_NO_PAGE_RETRY_AFTER_S)
    now = time.time()
    device_code = node_links.new_device_code()
    around = ipv6_48(source)
    asked = {
        "device_hash": node_links.device_hash(device_code),
        "machine_hash": machine_id,
        "device_type": device_type,
        "app_version": app_version,
        "source_hash": node_links.source_hash(source),
        "ipv6_48_hash": None if around is None else node_links.source_hash(around),
        "state": PENDING,
        "created_at": now,
        "expires_at": now + PENDING_S,
    }
    async with _transaction(session):
        # Every request sweeps the ones that are over, so what is left is live.
        await session.execute(delete(NodeLinkRequest).where(NodeLinkRequest.expires_at < now))
        waiting = select(func.count(), func.min(NodeLinkRequest.expires_at)).where(NodeLinkRequest.state == PENDING)
        same_source = waiting.where(NodeLinkRequest.source_hash == asked["source_hash"])
        count, first_ends = (await session.execute(same_source)).one()
        if count >= MAX_PENDING_PER_SOURCE:
            raise _rate_limited(first_ends - now)
        if around is not None:
            same_48 = waiting.where(NodeLinkRequest.ipv6_48_hash == asked["ipv6_48_hash"])
            count, first_ends = (await session.execute(same_48)).one()
            if count >= MAX_PENDING_PER_IPV6_48:
                raise _crowded_out(source, first_ends - now)
        count, _ = (await session.execute(waiting)).one()
        if count >= MAX_PENDING:
            raise _crowded_out(source, _FULL_RETRY_AFTER_S)
        user_code = typed_codes.shown(await _add_with_user_code(session, asked))
    return Started(device_code, user_code, page, f"{page}/{user_code}")


async def _add_with_user_code(session: AsyncSession, asked: dict[str, Any]) -> str:
    """Flush the request under a user code no other live request has."""
    for _ in range(_USER_CODE_ATTEMPTS):
        code = typed_codes.make(USER_CODE_LETTERS)
        # A savepoint, so a clash takes back this attempt alone.
        with suppress(IntegrityError):
            async with session.begin_nested():
                session.add(NodeLinkRequest(user_code_hash=node_links.user_code_hash(code), **asked))
            return code
    raise LinkRefused(503, "unavailable", retry_after_s=_BUSY_RETRY_AFTER_S)


async def poll(session: AsyncSession, *, source: str, device_code: str) -> Standing:
    """Where the request behind `device_code` stands. Writes nothing."""
    _spend(source, "poll")
    device = node_links.device_hash(device_code)
    async with _transaction(session):
        request = await session.scalar(
            select(NodeLinkRequest)
            .where(NodeLinkRequest.device_hash == device, NodeLinkRequest.expires_at >= time.time())
            .execution_options(populate_existing=True)
        )
        state = None if request is None else request.state
        if request is not None and request.state == REGISTERED:
            # Until its token is used, the answer that carried it may have been lost.
            unused = request.node_id is not None and await _token_unused(session, request.node_id)
            state = APPROVED if unused else None
    if state == PENDING:
        return _pacing.poll(device)
    if state == APPROVED:
        return Standing("approved", _pacing.interval(device, ended=False))
    return Standing("expired" if state is None else "denied", _pacing.interval(device, ended=True))


async def _token_unused(session: AsyncSession, node_id: str) -> bool:
    """Whether the node has a live token that has never been used."""
    used = (
        await session.scalars(
            select(NodeToken.last_used_at).where(NodeToken.node_id == node_id, NodeToken.revoked_at.is_(None))
        )
    ).all()
    return bool(used) and all(at is None for at in used)


async def register(
    session: AsyncSession,
    *,
    source: str,
    device_code: str,
    machine_id: str,
    board_model: str,
    agreements: "LinkAgreements",
    config: dict[str, Any],
) -> Registered:
    """Turn an approval into a node with a token, in one transaction.

    What the approval relied on is asked again under the lock: it may be a day
    old. The configuration is looked at last, so nobody without a good approval
    learns anything from it, and one that is refused leaves the approval good.

    A computer that lost the answer may ask again with the same code until the
    token has been used. It gets the same node with a fresh token.
    """
    _spend(source, "register")
    device = node_links.device_hash(device_code)
    async with _transaction(session):
        grant = await _take_grant(session, device, machine_id)
        # Read behind the lock, so nothing here is dated before what it waited for.
        now = datetime.now(UTC)
        account = await _active_account(session, grant.user_id)
        held = await desktops.held_by(session, str(account.id))
        if grant.node_id is not None:
            taken = await _registered_as(session, held, grant.node_id, machine_id)
        else:
            taken = await _chosen(session, held, grant, now)
        try:
            fields = validate_config(config)
        except ConfigInvalid as exc:
            # The name of a key the caller made up can be any length.
            raise LinkRefused(400, "invalid_config", detail=exc.field[:_MAX_DETAIL]) from None
        node, token = await _write_registration(session, grant, account, taken, board_model, agreements, fields, now)

    # Before the pipeline can hand on a frame: until then both may still say
    # what was true of the node before this.
    probation.invalidate()
    publication.invalidate()
    await register_with_pipeline(session, node)
    return Registered(node.node_id, node.node_ref, token, node.active_config_version)


async def _write_registration(
    session: AsyncSession,
    grant: Row[Any],
    account: User,
    taken: Held | None,
    board_model: str,
    agreements: "LinkAgreements",
    fields: dict[str, Any],
    now: datetime,
) -> tuple[Node, str]:
    """The node, its owner, its configuration, its epoch and its one live token.

    `taken` is the desktop it becomes, None for a new one, and `fields`
    validate_config's output.
    """
    again = grant.node_id is not None
    # The same computer, whichever way it comes to register a second time.
    kind = "linked_again" if again else _KINDS[grant.choice]
    if taken is None:
        node = await add_with_minted_id(
            session, DESKTOP, lambda node_id: Node(node_id=node_id, node_ref=mint_node_ref(), first_seen_at=now)
        )
        desktop = Desktop(node_id=node.node_id)
    else:
        desktop = taken.desktop
        node = await session.get_one(Node, desktop.node_id, populate_existing=True)
        await revoke_tokens(session, node.node_id, reason="reissued" if again else kind)
    # An owner who unlinked the node gets back all of its history.
    since = desktop.released_owned_since or now
    await _give_to(session, node.node_id, account, since=since, now=now)

    node.status = "active"
    node.board_model = board_model
    node.last_seen_at = now
    # No remote management record: nobody manages a desktop remotely.
    node.licence_version = agreements.licence.version
    node.licence_accepted_at = agreements.licence.accepted_at
    # A computer's setup doesn't ask about the location: it always sends "public".
    # So a choice its owner made on the site, stored without a version, stands,
    # whatever the date on the computer's record.
    asked = agreements.publication
    if node.publication_chosen_at is None or node.publication_version is not None:
        node.publication = asked.choice
        node.publication_version = asked.version
        node.publication_chosen_at = asked.accepted_at
    version = await upsert_config(session, node.node_id, fields)
    reconfigured = version != node.active_config_version
    node.active_config_version = version

    if not again:
        desktop.machine_hash = grant.machine_hash
        desktop.device_type = grant.device_type
        desktop.app_version = grant.app_version
        desktop.linked_at = now
        desktop.released_by_user_id = None
        desktop.released_owned_since = None
        session.add(desktop)
        await session.flush()
    # Registering again is the same epoch, unless it says it stands somewhere
    # else: the epoch's positions are the ones its data is measured by.
    if not again or reconfigured:
        await start_epoch(session, desktop, fields, kind=kind, actor=str(account.id), now=now)

    this = NodeLinkRequest.device_hash == grant.device_hash
    await session.execute(update(NodeLinkRequest).where(this).values(node_id=node.node_id))
    # Only the last computer to register as this node may do it again.
    await session.execute(delete(NodeLinkRequest).where(NodeLinkRequest.node_id == node.node_id, ~this))
    return node, await mint_token(session, node.node_id)


async def _take_grant(session: AsyncSession, device: str, machine_id: str) -> Row[Any]:
    """Mark the approved request registered, and return what its owner decided.

    A write, and the transaction's first statement. `node_id` is the node of an
    earlier registration with this code, None for the first.
    """
    now = time.time()
    grant = (
        await session.execute(
            update(NodeLinkRequest)
            .where(
                NodeLinkRequest.device_hash == device,
                NodeLinkRequest.machine_hash == machine_id,
                NodeLinkRequest.state.in_((APPROVED, REGISTERED)),
                NodeLinkRequest.expires_at >= now,
            )
            .values(state=REGISTERED, registered_at=now)
            .returning(
                NodeLinkRequest.device_hash,
                NodeLinkRequest.machine_hash,
                NodeLinkRequest.user_id,
                NodeLinkRequest.choice,
                NodeLinkRequest.chosen_node_id,
                NodeLinkRequest.node_id,
                NodeLinkRequest.device_type,
                NodeLinkRequest.app_version,
            )
            .execution_options(synchronize_session=False)
        )
    ).one_or_none()
    if grant is None:
        raise _invalid()
    return grant


async def _active_account(session: AsyncSession, user_id: str) -> User:
    account_id = parse_account_id(user_id)
    account = None if account_id is None else await session.get(User, account_id, populate_existing=True)
    if account is None or not account.is_active:
        raise _invalid()
    return account


async def _registered_as(session: AsyncSession, held: list[Held], node_id: str, machine_id: str) -> Held:
    """The node an earlier registration with this code made, while nothing has
    happened to it since."""
    for one in held:
        if one.desktop.node_id == node_id and one.linked and one.status == "active":
            if one.desktop.machine_hash == machine_id and await _token_unused(session, node_id):
                return one
    raise _invalid()


async def _chosen(session: AsyncSession, held: list[Held], grant: Row[Any], now: datetime) -> Held | None:
    """The node the owner chose for this computer to become, None for a new one,
    if it is still theirs to give."""
    if desktops.machine_blocked(held, grant.machine_hash):
        raise _invalid()
    one = None
    if grant.choice != "new":
        one = next((one for one in held if one.desktop.node_id == grant.chosen_node_id), None)
        if one is None or one.status == "blocked" or grant.choice not in _KINDS:
            raise _invalid()
        if grant.choice == "same" and one.desktop.machine_hash != grant.machine_hash:
            raise _invalid()
    # One they have already takes no other place.
    if one is None or not (one.linked and one.status == "active"):
        places = await desktops.places_taken(session, grant.user_id, now=now.timestamp(), besides=grant.device_hash)
        if places >= MAX_DESKTOPS_PER_ACCOUNT:
            raise LinkRefused(403, "desktop_limit")
    return one


async def _give_to(session: AsyncSession, node_id: str, account: User, *, since: datetime, now: datetime) -> None:
    """Make the node the account's, claimed with the address it has now. One
    that is theirs already stays theirs since when it was."""
    owner = str(account.id)
    claim = await session.get(NodeClaim, node_id, populate_existing=True)
    if claim is None:
        claim = NodeClaim(node_id=node_id)
        session.add(claim)
    if claim.user_id != owner:
        # In one statement with the owner, or the table's trigger drops the start.
        claim.user_id = owner
        claim.owned_since = since
        claim.owned_since_user_id = owner
        claim.updated_at = now
    claim.email = account.email
    claim.verified = True
    claim.undeliverable = False
    claim.declined = False
    await session.flush()
    await drop_challenge(session, node_id)
