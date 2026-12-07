"""Tell a node's owner when it goes offline, and once more when it is back.

The watcher reads the server's own view of each node, as the offline sweep
leaves it (routes/admin.py, check_node_health): offline is "disconnected" with
no heartbeat for over NODE_OFFLINE_THRESHOLD_S, online is "active", and
anything else says nothing yet. Only a node with an owner is watched, and only
that owner is told.

- Episode: a node's time offline, from its last heartbeat until it is heard
  again. One costs at most one "offline" push, and "back online" follows only
  an "offline" Expo took, to the same account in the same tenure.
- Cooldown: at most one "offline" push to an account about a node per
  PUSH_OFFLINE_COOLDOWN_S (an hour by default), counted across episodes. An
  outage that begins inside it is held, and told when it ends if the node is
  still dark; one that is over by then is never told. So a flapping node costs
  its owner two pushes in that time at most, while an outage that lasts is
  always told. Another account, a new owner, is not held by pushes it never
  had. The 120 s threshold is the debounce, so a first outage is told at once.
- Tenure: "offline" goes to the owner only when their tenure began before the
  node fell silent. A node taken over while dark is never reported to the new
  owner, and the next owner never hears of the last one's episode.
- Grace: status is primed from nodes.last_seen_at at startup, without events,
  and a long deploy primes every node offline, so nothing is evaluated until
  the sweep has had one pass after a full threshold.
- Baseline: the first observation of a node (push just turned on, the node just
  claimed) is recorded without a push. A node already dark is not news.
- Lease: one process evaluates at a time, the holder of push_leases'
  "push-watcher" row, which it renews each pass and loses two minutes after its
  last.
- Claim: each transition is won by one conditional UPDATE against the version
  it was read at, and committed, before anything is sent. A second process, or
  a restart overlapping the old one, finds the transition taken and sends
  nothing.
- Settle: what the sender reports of an "offline" push decides the episode
  (core/push.py, Delivery). Taken, it is the episode's one push. Perhaps
  taken, its answer lost, it is never sent again and owed no "back online",
  and the cooldown counts it as sent. Not taken for a reason that may clear,
  the claim is undone and a later pass sends it again: a minute after the
  first send, then 2, 4 and 8 minutes after each next one, five sends an
  episode at most, and only until the outage is a day old. Otherwise nobody
  is told of the episode. Each write is conditional on the claim, as the node
  coming back closes it. A write the database refuses is tried a few times,
  then kept in memory and made at the start of the next pass, before that
  pass decides anything.
- Silence: a push counts it from the node's latest heartbeat, the episode's
  start deciding only the tenure and the day's cut.

A push goes to Expo again only when its request surely never reached Expo, or
Expo asked to have it again (services/push_sender.py). So an episode's push
reaches Expo once, unless Expo took it and still answered with a server error,
and costs at most five sends, of up to four requests each, whatever Expo does.

An episode's state (node_push_episodes.status):
- online: heard. Nothing is open.
- pending: offline, its "offline" push owed but held, by the owner's cooldown
  or by the wait after a send that may yet go through (attempts counts the
  sends). Each pass looks at it again, and the node coming back closes it
  with no push.
- sending: offline, its push claimed and with the sender, or what became of
  it kept in memory for the next pass. A process that stops before that is
  written leaves it so, and the node coming back closes it with no push.
- offline: offline and settled. notified_user_id is the account whose push
  Expo took, owed "back online", or null when nobody is told.

A push names the node by the ref its owner sees, never by its id, label,
config name or position: it passes through Expo, Apple and Google.
"""

import asyncio
import logging
import math
import os
import socket
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from config.constants import NODE_HEALTH_CHECK_INTERVAL_S, NODE_OFFLINE_THRESHOLD_S
from core import state
from core.auth import tenure_start
from core.nodes import NodeClaim
from core.push import Delivery, NodePushEpisode, NodePushMute, NotificationPreference, PushLease
from core.users import async_session_maker
from services import push_config
from services.node_refs import owner_identity
from services.push_config import PushNote

logger = logging.getLogger(__name__)

SendFn = Callable[[Sequence[PushNote]], Awaitable[Sequence[Delivery]]]

_LEASE_NAME = "push-watcher"
_LEASE_S = 120
# push_leases.holder's width.
_HOLDER_MAX = 64
# The sweep's threshold, then one of its passes.
_GRACE_S = NODE_OFFLINE_THRESHOLD_S + NODE_HEALTH_CHECK_INTERVAL_S
_ONLINE = "online"
_PENDING = "pending"
_SENDING = "sending"
_OFFLINE = "offline"
# An "offline" push not out a day after its outage began is no longer news.
_GIVE_UP_AFTER = timedelta(hours=24)
# An episode's "offline" push goes to the sender this many times at most,
# waiting this long after the first send and twice as long after each next.
_MAX_SENDS = 5
_FIRST_WAIT = timedelta(minutes=1)
# A settle write the database refuses is made this many times in all, waiting
# this long after the first try and twice as long after the second.
_SETTLE_TRIES = 3
_SETTLE_WAIT_S = 0.5


@dataclass(frozen=True)
class _Claimed:
    """A push whose transition this pass won."""

    node_id: str
    note: PushNote
    # An "offline" push's alone, for settling it: when its outage began, the
    # cooldown stamp the claim replaced, which a push nobody took puts back,
    # and which of the episode's sends it is.
    began: datetime | None = None
    replaced: dict | None = None
    attempt: int = 0


@dataclass(frozen=True)
class _Settlement:
    """What became of a claimed "offline" push, for its episode while the
    claim made at `version` stands."""

    node_id: str
    version: datetime
    values: dict


# Settlements the database refused, by node: known to this process alone, and
# written at the start of its next pass.
_unsettled: dict[str, _Settlement] = {}


async def evaluate_once(now: datetime, *, started_at: datetime, holder: str, send: SendFn) -> bool:
    """One pass at `now`: write what became of the last pass's pushes if the
    database refused it then, claim every transition owed a push, hand what was
    won to `send` in one call, and settle each "offline" push by what became of
    it. Returns whether the pass ran, which it does only after the startup
    grace and while `holder` has the lease. Raises the database's error when
    a settlement could not be written, having kept it for the next pass.
    """
    if now < started_at + timedelta(seconds=_GRACE_S):
        return False
    if _unsettled:
        # Before anything is decided: a row still "sending" would close with
        # no push when its node is heard, though the owner was told.
        await _record(list(_unsettled.values()))
    if not await take_lease(_LEASE_NAME, now, holder):
        return False
    silent = _observe(now)
    claimed = await _claim(now, silent) if silent else []
    if claimed:
        notes = [claim.note for claim in claimed]
        try:
            outcomes = list(await send(notes))
        except Exception as exc:
            # Only the kind of failure is logged: what a sender raises can carry
            # a device token. The sender raises before Expo has taken anything.
            logger.error("Push watcher could not send %d notifications (%s)", len(notes), type(exc).__name__)
            outcomes = [Delivery.RETRY] * len(notes)
        await _settle(now, claimed, outcomes)
    return True


async def watch_task() -> None:
    """The lifespan's task where PUSH_NOTIFICATIONS_ENABLED=1, the only place
    main.py starts it: a pass every NODE_HEALTH_CHECK_INTERVAL_S, then the
    receipts of earlier pushes after each pass this process ran.
    """
    # Here rather than with this module, which main.py imports whether or not
    # push is on.
    from services import push_sender

    started_at = datetime.now(UTC)
    suffix = f":{os.getpid()}:{uuid4().hex[:8]}"
    # Cut from the host name, so two processes on one host never share a holder.
    holder = socket.gethostname()[: _HOLDER_MAX - len(suffix)] + suffix
    logger.info("Watching owned nodes for offline pushes as %s", holder)
    while True:
        await asyncio.sleep(NODE_HEALTH_CHECK_INTERVAL_S)
        now = datetime.now(UTC)
        try:
            if await evaluate_once(now, started_at=started_at, holder=holder, send=push_sender.deliver):
                await push_sender.check_receipts(now=now)
        except SQLAlchemyError as exc:
            # The kind of failure and nothing else: a database error's text
            # quotes its statement's parameters, push tokens among them.
            logger.error("Push watcher pass failed (%s)", type(exc).__name__)
        except Exception:
            logger.exception("Push watcher pass failed")


async def take_lease(name: str, now: datetime, holder: str) -> bool:
    """Take or renew the push_leases row `name` for `holder`, and say whether it has it.

    One statement, so two processes cannot both find it free: the row is
    written when it is missing, has run out, or is this holder's already.
    """
    until = now + timedelta(seconds=_LEASE_S)
    async with async_session_maker() as session:
        written = await session.execute(
            sqlite_insert(PushLease)
            .values(name=name, holder=holder, expires_at=until)
            .on_conflict_do_update(
                index_elements=[PushLease.name],
                set_={"holder": holder, "expires_at": until},
                where=or_(PushLease.expires_at <= now, PushLease.holder == holder),
            )
        )
        await session.commit()
    return cast(CursorResult, written).rowcount == 1


def _observe(now: datetime) -> dict[str, datetime | None]:
    """Each node the server has a word on: the heartbeat an offline node has been
    silent since, or None for one that is online.

    Judged as the offline sweep judges it. A node marked disconnected but heard
    within the threshold, as a closed TCP connection leaves it, is no
    observation until the threshold has passed, nor is one whose heartbeat the
    sweep could not age.
    """
    with state.connected_nodes_lock:
        copied = [
            (node_id, info.get("status"), info.get("last_heartbeat")) for node_id, info in state.connected_nodes.items()
        ]
    silent: dict[str, datetime | None] = {}
    for node_id, status, heartbeat in copied:
        if status == "active":
            silent[node_id] = None
        elif status == "disconnected" and (heard := _heard_at(heartbeat)) is not None:
            if (now - heard).total_seconds() > NODE_OFFLINE_THRESHOLD_S:
                silent[node_id] = heard
    return silent


def _heard_at(heartbeat: object) -> datetime | None:
    if not isinstance(heartbeat, str) or not heartbeat:
        return None
    try:
        heard = datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
    except ValueError:
        return None
    return heard if heard.tzinfo is not None else None


async def _claim(now: datetime, silent: dict[str, datetime | None]) -> list[_Claimed]:
    """Record what changed for each owned node in `silent`, and return the pushes
    whose transitions this pass won, once they are committed."""
    async with async_session_maker() as session:
        owned = (
            await session.execute(
                select(
                    NodeClaim.node_id,
                    NodeClaim.user_id,
                    NodeClaim.owned_since,
                    NodeClaim.owned_since_user_id,
                    NodeClaim.updated_at,
                ).where(NodeClaim.node_id.in_(list(silent)), NodeClaim.user_id.is_not(None))
            )
        ).all()
        if not owned:
            return []
        node_ids = [row.node_id for row in owned]
        owners = {row.user_id for row in owned}
        # Rows, not entities, so the conditional updates below have nothing to sync.
        episodes = {
            row.node_id: row
            for row in await session.execute(
                select(NodePushEpisode.__table__).where(NodePushEpisode.node_id.in_(node_ids))
            )
        }
        choices = {
            row.user_id: row
            for row in await session.execute(
                select(
                    NotificationPreference.user_id,
                    NotificationPreference.node_offline,
                    NotificationPreference.node_online,
                ).where(NotificationPreference.user_id.in_(owners))
            )
        }
        mutes = set(
            (
                await session.execute(
                    select(NodePushMute.user_id, NodePushMute.node_id).where(NodePushMute.node_id.in_(node_ids))
                )
            )
            .tuples()
            .all()
        )
        cooldown = timedelta(seconds=push_config.offline_cooldown_s())

        baselines: list[dict] = []
        transitions: list[tuple[str, str, datetime, dict, _Claimed | None]] = []
        heard_again: list[tuple[str, datetime]] = []
        for node_id, owner, since, since_for, stamped in owned:
            heard = silent[node_id]
            row = episodes.get(node_id)
            if row is None:
                status = _ONLINE if heard is None else _OFFLINE
                baselines.append(
                    {
                        "node_id": node_id,
                        "status": status,
                        "changed_at": now,
                        "offline_since": heard,
                        "last_heard_at": heard,
                    }
                )
                continue
            tenure = tenure_start(owner, since, since_for, stamped)
            choice = choices.get(owner)
            muted = (owner, node_id) in mutes
            if heard is not None and row.status in (_ONLINE, _PENDING):
                pending = row.status == _PENDING
                # A new outage starts at the heartbeat, a held one where it began.
                began = row.offline_since if pending and row.offline_since else heard
                sends = row.attempts if pending else 0
                wanted = (
                    tenure is not None and tenure <= began and (choice is None or choice.node_offline) and not muted
                )
                held = (
                    row.last_offline_push_user_id == owner
                    and row.last_offline_push_at is not None
                    and now - row.last_offline_push_at < cooldown
                )
                if pending and now - began >= _GIVE_UP_AFTER:
                    step = _OFFLINE
                elif held and (wanted or pending):
                    # A held push is judged again only once the cooldown is over.
                    step = _PENDING
                elif sends and now - row.changed_at < _FIRST_WAIT * 2 ** (sends - 1):
                    # Not yet: the last send may clear, given time.
                    continue
                else:
                    step = _SENDING if wanted else _OFFLINE
                if step == row.status:
                    continue
                ref = None
                if step == _SENDING:
                    ref = await asyncio.to_thread(owner_identity, node_id)
                    # A node with no ref to name it by is told to nobody.
                    step = _SENDING if ref else _OFFLINE
                values = {
                    "status": step,
                    "changed_at": now,
                    "offline_since": began,
                    "last_heard_at": heard,
                    "attempts": sends,
                    "notified_user_id": None,
                    "notified_tenure": None,
                }
                claim = None
                if ref:
                    values.update(
                        attempts=sends + 1,
                        notified_user_id=owner,
                        notified_tenure=tenure,
                        last_offline_push_at=now,
                        last_offline_push_user_id=owner,
                    )
                    note = PushNote(
                        owner,
                        f"Node {ref} is offline",
                        f"RETINA has not heard from it for {_duration(now - heard)}.",
                        {"type": "node_offline", "node_ref": ref},
                    )
                    replaced = {
                        "last_offline_push_at": row.last_offline_push_at,
                        "last_offline_push_user_id": row.last_offline_push_user_id,
                    }
                    claim = _Claimed(node_id, note, began, replaced, sends + 1)
                transitions.append((node_id, row.status, row.changed_at, values, claim))
            elif heard is not None and (row.last_heard_at is None or heard > row.last_heard_at):
                # Heard for a moment between two passes, and silent again.
                heard_again.append((node_id, heard))
            elif heard is None and row.status != _ONLINE:
                # Only a settled push is owed "back online": one held or still
                # with the sender may never have reached anybody.
                owed = (
                    row.status == _OFFLINE
                    and row.notified_user_id == owner
                    and tenure is not None
                    and tenure == row.notified_tenure
                    and (choice is None or choice.node_online)
                    and not muted
                )
                ref = await asyncio.to_thread(owner_identity, node_id) if owed else None
                values = {
                    "status": _ONLINE,
                    "changed_at": now,
                    "offline_since": None,
                    "last_heard_at": None,
                    "attempts": 0,
                    "notified_user_id": None,
                    "notified_tenure": None,
                }
                claim = None
                if ref:
                    gone = row.last_heard_at
                    body = f"It was offline for {_duration(now - gone)}." if gone else "RETINA hears from it again."
                    note = PushNote(owner, f"Node {ref} is back online", body, {"type": "node_online", "node_ref": ref})
                    claim = _Claimed(node_id, note)
                transitions.append((node_id, row.status, row.changed_at, values, claim))

        claimed = []
        for node_id, was, version, values, claim in transitions:
            # Won only while the row is still as it was read: whoever wrote it
            # since took this transition.
            won = await session.execute(
                update(NodePushEpisode)
                .where(
                    NodePushEpisode.node_id == node_id,
                    NodePushEpisode.status == was,
                    NodePushEpisode.changed_at == version,
                )
                .values(**values)
            )
            if cast(CursorResult, won).rowcount == 1 and claim is not None:
                claimed.append(claim)
        for node_id, heard in heard_again:
            # Only ever later, and the version left alone: no transition is taken.
            await session.execute(
                update(NodePushEpisode)
                .where(
                    NodePushEpisode.node_id == node_id,
                    or_(NodePushEpisode.last_heard_at.is_(None), NodePushEpisode.last_heard_at < heard),
                )
                .values(last_heard_at=heard)
            )
        if baselines:
            await session.execute(
                sqlite_insert(NodePushEpisode)
                .values(baselines)
                .on_conflict_do_nothing(index_elements=[NodePushEpisode.node_id])
            )
        await session.commit()
    return claimed


async def _settle(now: datetime, claimed: list[_Claimed], outcomes: list[Delivery]) -> None:
    """Record what became of each "offline" push in `claimed`, sent at `now`.

    Taken, the episode is settled with its owner told. Perhaps taken, it is
    settled with nobody told, and the cooldown stamp the claim wrote stays.
    Otherwise the claim is undone and that stamp put back, as nothing reached
    the owner: held for a later pass when the failure may clear, the push has
    had fewer than _MAX_SENDS sends and the outage is under a day old, or else
    settled with nobody told.
    """
    settlements = []
    failed = again = 0
    for claim, outcome in zip(claimed, outcomes, strict=True):
        if claim.began is None or claim.replaced is None:
            # "Back online": nothing follows it.
            continue
        values: dict = {"status": _OFFLINE}
        if outcome is not Delivery.ACCEPTED:
            retry = outcome is Delivery.RETRY and claim.attempt < _MAX_SENDS and now - claim.began < _GIVE_UP_AFTER
            values = {"status": _PENDING if retry else _OFFLINE, "notified_user_id": None, "notified_tenure": None}
            if outcome is not Delivery.UNKNOWN:
                values.update(claim.replaced)
            failed += 1
            again += retry
        settlements.append(_Settlement(claim.node_id, now, values))
    if failed:
        logger.warning("%d offline pushes were not taken; %d to be sent again", failed, again)
    await _record(settlements)


async def _record(settlements: list[_Settlement]) -> None:
    """Write each settlement in a transaction of its own, conditional on its
    claim still standing: the row "sending" at the version the claim wrote.

    A write the database refuses (OperationalError: another writer holding it
    past busy_timeout) is tried _SETTLE_TRIES times in all, a short wait
    between tries. Past that, it and every one after it are kept in
    _unsettled for the next pass, and the error is raised.
    """
    for index, settlement in enumerate(settlements):
        for attempt in range(1, _SETTLE_TRIES + 1):
            try:
                async with async_session_maker() as session:
                    await session.execute(
                        update(NodePushEpisode)
                        .where(
                            NodePushEpisode.node_id == settlement.node_id,
                            NodePushEpisode.status == _SENDING,
                            NodePushEpisode.changed_at == settlement.version,
                        )
                        .values(**settlement.values)
                    )
                    await session.commit()
            except OperationalError:
                if attempt < _SETTLE_TRIES:
                    await asyncio.sleep(_SETTLE_WAIT_S * 2 ** (attempt - 1))
                    continue
                kept = settlements[index:]
                _unsettled.update((later.node_id, later) for later in kept)
                logger.warning("Could not record what became of %d offline pushes; kept for the next pass", len(kept))
                raise
            _unsettled.pop(settlement.node_id, None)
            break


def _duration(elapsed: timedelta) -> str:
    """`elapsed` as a push states it: whole minutes under an hour, whole hours
    under two days, whole days beyond, and never less than a minute."""
    minutes = max(1, math.floor(elapsed.total_seconds() / 60))
    if minutes < 60:
        count, unit = minutes, "minute"
    elif minutes < 2880:
        count, unit = minutes // 60, "hour"
    else:
        count, unit = minutes // 1440, "day"
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"
