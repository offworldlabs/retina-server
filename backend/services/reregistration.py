"""Whether a registered node may register again, and the approvals that let it.

A node that is already registered registers again only with its owner's or an
administrator's approval, or when it has no verified owner and nothing has been
heard from it for REREGISTER_QUIET_S. An approval (core/nodes.py,
NodeReregisterApproval) is good for one registration, until
REREGISTER_APPROVAL_TTL_S after it was given. An owner's approval counts only
while the account that gave it is still the node's verified owner: a
node_claims row with `user_id` set and `verified` true. An owner an
administrator assigned is not verified, and is no owner here.

Both settings are read at every call, and a value that is not usable is the
default, with a warning: REREGISTER_QUIET_S 7200 (0 to 8640000000, which is
100000 days) and REREGISTER_APPROVAL_TTL_S 86400 (60 to 8640000000).

Nothing here commits: the caller owns the transaction, and the writes flush.
Every `now` is an aware UTC datetime.

Public:

- MAIL_INTERVAL_S: the shortest time between two mails to a node's owner about
  its held attempts.
- setting(name, default, parse, usable): one environment setting, read as above.
- quiet_s(), approval_ttl_s(): the two settings, in seconds.
- verified_owner(session, node_id): the verified owner's account id, or None.
- open_approval(session, node_id, now): the approval a registration of the node
  at `now` would use, or None.
- status(session, node_id, now): what the owner's and the administrator's pages
  show, as JSON: the latest held attempt and the open approval.
- allow(session, node_id, role=, user_id=, by=, now=): give the node a new
  approval in place of any it had.
- cancel(session, node_id, by=, now=): cancel the node's approvals.

For POST /v1/nodes/register (routes/node_register.py), on a node_id that has a
row already:

- admit(session, node_id, now): whether the node may register again at `now`,
  and how, claimed so no second registration can use the same approval or the
  same silence.
- hold(session, node, now): record an attempt that may not, and queue its
  owner's mail when one is due.
- registered(session, node_id, now): close what a registration leaves behind.
"""

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import Select, and_, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from core import state
from core.nodes import Node, NodeClaim, NodeLabel, NodeReregisterApproval, NodeReregisterHold, NodeToken
from core.users import User, parse_account_id
from services import mail, mail_outbox, mail_templates

__all__ = [
    "MAIL_INTERVAL_S",
    "admit",
    "allow",
    "approval_ttl_s",
    "cancel",
    "hold",
    "open_approval",
    "quiet_s",
    "registered",
    "setting",
    "status",
    "verified_owner",
]

logger = logging.getLogger(__name__)

#: The shortest time, in seconds, between two mails to a node's owner about its
#: held attempts.
MAIL_INTERVAL_S = 6 * 3600

#: Who gives an approval, as NodeReregisterApproval.granted_by_role holds it.
_ROLES = ("owner", "admin")

# Far past any real wait or lifetime, and short of what a date can hold: beyond it, the date arithmetic would fail.
_MAX_S = 100_000 * 86_400


# ── Configuration ─────────────────────────────────────────────────────────────


def setting[T](name: str, default: str, parse: Callable[[str], T], usable: Callable[[T], bool]) -> T:
    """The environment variable `name` parsed, or `default` parsed when it is
    unset or blank, and with a warning when it does not parse or is not usable.

    Read at every call rather than at import: main.py calls load_dotenv() after
    the imports, so an import-time read would miss backend/.env.
    """
    raw = os.getenv(name)
    if raw is not None and raw.strip():
        try:
            value = parse(raw.strip())
        except ValueError:
            pass
        else:
            if usable(value):
                return value
        logger.warning("%s=%r is not a usable value, using %s", name, raw, default)
    return parse(default)


def quiet_s() -> int:
    """How long nothing may have been heard from a node with no verified owner
    before it registers again without an approval."""
    return setting("REREGISTER_QUIET_S", "7200", int, lambda v: 0 <= v <= _MAX_S)


def approval_ttl_s() -> int:
    """How long an approval stays good after it is given."""
    return setting("REREGISTER_APPROVAL_TTL_S", "86400", int, lambda v: 60 <= v <= _MAX_S)


# ── Owner and approvals ───────────────────────────────────────────────────────


def _verified_owner_of(node_id: str) -> Select[tuple[str | None]]:
    # The one definition of a verified owner, for the lookup and for _open's
    # subquery alike.
    return select(NodeClaim.user_id).where(
        NodeClaim.node_id == node_id, NodeClaim.user_id.is_not(None), NodeClaim.verified.is_(True)
    )


def _unclosed() -> ColumnElement[bool]:
    """Neither used nor cancelled, expired or not: the rows the partial unique
    index allows one of per node."""
    return and_(NodeReregisterApproval.used_at.is_(None), NodeReregisterApproval.cancelled_at.is_(None))


def _open(node_id: str, now: datetime) -> ColumnElement[bool]:
    """The approvals of the node a registration at `now` may use: unclosed, not
    expired, and given by an administrator or by the node's verified owner as
    it is at the time of the statement.

    The owner is a subquery, so the condition reads the same in a later write's
    WHERE. With no verified owner the subquery is NULL, the comparison is never
    true, and only an administrator's approval is open.
    """
    return and_(
        NodeReregisterApproval.node_id == node_id,
        _unclosed(),
        NodeReregisterApproval.expires_at > now,
        or_(
            NodeReregisterApproval.granted_by_role == "admin",
            NodeReregisterApproval.granted_by_user_id == _verified_owner_of(node_id).scalar_subquery(),
        ),
    )


async def verified_owner(session: AsyncSession, node_id: str) -> str | None:
    """The account id of the node's verified owner, or None: no owner, or one an
    administrator assigned that nobody confirmed."""
    return await session.scalar(_verified_owner_of(node_id))


async def open_approval(session: AsyncSession, node_id: str, now: datetime) -> NodeReregisterApproval | None:
    """The approval a registration of the node at `now` would use, or None.

    An owner's approval given by an account that is no longer the node's
    verified owner is not open. There is at most one: the partial unique index
    allows one unclosed row per node.
    """
    return await session.scalar(
        select(NodeReregisterApproval).where(_open(node_id, now)).execution_options(populate_existing=True)
    )


def _epoch(when: datetime | None) -> float | None:
    return None if when is None else when.timestamp()


async def status(session: AsyncSession, node_id: str, now: datetime) -> dict[str, Any]:
    """What the owner's and the administrator's pages show, times in epoch seconds:

        {"node_id": node_id,
         "held_at": <the latest held attempt since the node last registered> | None,
         "approval": None | {"created_at": ..., "expires_at": ..., "granted_by": "owner" | "admin"}}

    `approval` is open_approval's, so an owner's approval given before the node
    changed hands reads None. `granted_by` is the role that gave it, never who.
    """
    held_at = await session.scalar(select(NodeReregisterHold.last_held_at).where(NodeReregisterHold.node_id == node_id))
    approval = await open_approval(session, node_id, now)
    return {
        "node_id": node_id,
        "held_at": _epoch(held_at),
        "approval": None
        if approval is None
        else {
            "created_at": approval.created_at.timestamp(),
            "expires_at": approval.expires_at.timestamp(),
            "granted_by": approval.granted_by_role,
        },
    }


async def _close(session: AsyncSession, node_id: str, *, by: str, now: datetime) -> int:
    closed = await session.execute(
        update(NodeReregisterApproval)
        .where(NodeReregisterApproval.node_id == node_id, _unclosed())
        .values(cancelled_at=now, cancelled_by=by)
    )
    return cast(CursorResult, closed).rowcount


async def allow(
    session: AsyncSession, node_id: str, *, role: str, user_id: str | None, by: str, now: datetime
) -> NodeReregisterApproval:
    """Give the node an approval good until approval_ttl_s() after `now`, and
    return it.

    Every unclosed row of the node is cancelled first, by `by`, an expired one
    included, since the partial unique index counts it: a new approval replaces
    the last with a fresh expiry. `role` is 'owner' or 'admin'. An owner's
    approval names the owner's account in `user_id`, as node_claims.user_id
    holds it; ValueError otherwise. `by` is the granter's address, for the
    record. Who may give an approval is the caller's check.
    """
    if role not in _ROLES:
        raise ValueError(f"role must be one of {_ROLES}, not {role!r}")
    if role == "owner" and user_id is None:
        raise ValueError("an owner's approval names the owner's account in user_id")
    await _close(session, node_id, by=by, now=now)
    approval = NodeReregisterApproval(
        node_id=node_id,
        created_at=now,
        expires_at=now + timedelta(seconds=approval_ttl_s()),
        granted_by_role=role,
        granted_by_user_id=user_id,
        granted_by=by,
    )
    session.add(approval)
    await session.flush()
    return approval


async def cancel(session: AsyncSession, node_id: str, *, by: str, now: datetime) -> int:
    """Cancel every unclosed row of the node, by `by`, and return how many there
    were. An expired row counts; a second call finds none and returns 0."""
    return await _close(session, node_id, by=by, now=now)


# ── Registering again ─────────────────────────────────────────────────────────


def _rowcount(result: object) -> int:
    return cast(CursorResult, result).rowcount


def _heartbeat_at(node_id: str, now: datetime) -> datetime | None:
    """The node's last heartbeat in this process's registry, or None.

    A stamp that is not ISO 8601 (a TCP heartbeat stores the node's own as
    sent) cannot be aged, and reads as `now`: a node that is heartbeating is
    not silent, whatever its clock writes.
    """
    with state.connected_nodes_lock:
        stamp = (state.connected_nodes.get(node_id) or {}).get("last_heartbeat")
    if not stamp:
        return None
    if not isinstance(stamp, str):
        return now
    try:
        heard = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return now
    return heard if heard.tzinfo else heard.replace(tzinfo=UTC)


async def _last_heard(session: AsyncSession, node_id: str, now: datetime) -> datetime | None:
    """The latest sign of the node: its row's last_seen_at, its newest token,
    and this process's last heartbeat and frame from it. None when there is
    none of them."""
    seen = await session.scalar(select(Node.last_seen_at).where(Node.node_id == node_id))
    issued = await session.scalar(select(func.max(NodeToken.issued_at)).where(NodeToken.node_id == node_id))
    frames = state.recent_node_frames().get(node_id, ())
    framed = datetime.fromtimestamp(max(frames), UTC) if frames else None
    return max((t for t in (seen, issued, _heartbeat_at(node_id, now), framed) if t is not None), default=None)


async def admit(session: AsyncSession, node_id: str, now: datetime) -> str | None:
    """Whether the registered node may register again at `now`, and how: "approval
    by owner", "approval by admin" or "quiet". None when it may not.

    An open approval is used first; with none, a node with no verified owner
    that nothing has been heard from for quiet_s() may. Each is claimed by a
    conditional write in the caller's transaction that restates what the
    database holds of the condition, so a second registration racing this one
    finds the approval used or the node just heard from, and is held. A frame,
    or a heartbeat not yet stored, is only in this process's memory: one that
    arrives between the check and the write is not seen. That write leaves the
    transaction holding SQLite's write lock, and the caller commits.
    """
    approval = await open_approval(session, node_id, now)
    if approval is not None:
        used = await session.execute(
            update(NodeReregisterApproval)
            .where(NodeReregisterApproval.id == approval.id, _open(node_id, now))
            .values(used_at=now)
            .execution_options(synchronize_session=False)
        )
        if _rowcount(used) == 1:
            return f"approval by {approval.granted_by_role}"
    if await verified_owner(session, node_id) is not None:
        return None
    cutoff = now - timedelta(seconds=quiet_s())
    heard = await _last_heard(session, node_id, now)
    if heard is not None and heard > cutoff:
        return None
    # The node's own stamp is what a racing registration or heartbeat writes,
    # so it is the one the claim compares; it moves to `now` as registering does.
    claimed = await session.execute(
        update(Node)
        .where(
            Node.node_id == node_id,
            or_(Node.last_seen_at.is_(None), Node.last_seen_at <= cutoff),
            ~_verified_owner_of(node_id).exists(),
        )
        .values(last_seen_at=now)
        .execution_options(synchronize_session=False)
    )
    return "quiet" if _rowcount(claimed) == 1 else None


async def _owner_mail(session: AsyncSession, node: Node, owner: str, now: datetime) -> mail.Message | None:
    """The mail telling the node's verified owner it tried to register again,
    or None when it cannot go: mail unavailable, or no account behind the owner."""
    reason = mail_outbox.unavailable()
    account_id = parse_account_id(owner)
    account = None if account_id is None else await session.get(User, account_id)
    link = mail.link_to(f"/nodes/{node.node_ref}")
    if reason is not None or account is None or link is None:
        logger.info("reregistration: no mail to the owner of %s: %s", node.node_id, reason or "no account to mail")
        return None
    # Their own name for the node, which is theirs only while they own it.
    label = await session.scalar(
        select(NodeLabel.label).where(NodeLabel.node_id == node.node_id, NodeLabel.user_id == owner)
    )
    rendered = mail_templates.reregister_held(label or node.node_ref, now, link)
    return mail.Message(to=account.email, subject=rendered.subject, text=rendered.text, html=rendered.html)


async def hold(session: AsyncSession, node: Node, now: datetime) -> bool:
    """Record that the registered node asked to register again at `now` and may
    not, and say whether a mail to its verified owner was queued.

    Writes the hold and the mail and nothing of the node's. The owner is mailed
    at most once per MAIL_INTERVAL_S, claimed by a conditional write so two
    held attempts at once queue one mail. The caller commits, then calls
    mail_outbox.wake() when this returned True.
    """
    await session.execute(
        sqlite_insert(NodeReregisterHold)
        .values(node_id=node.node_id, last_held_at=now)
        .on_conflict_do_update(index_elements=[NodeReregisterHold.node_id], set_={"last_held_at": now})
    )
    owner = await verified_owner(session, node.node_id)
    message = None if owner is None else await _owner_mail(session, node, owner, now)
    if message is None:
        return False
    slot = await session.execute(
        update(NodeReregisterHold)
        .where(
            NodeReregisterHold.node_id == node.node_id,
            or_(
                NodeReregisterHold.last_mailed_at.is_(None),
                NodeReregisterHold.last_mailed_at <= now - timedelta(seconds=MAIL_INTERVAL_S),
            ),
        )
        .values(last_mailed_at=now)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(slot) != 1:
        return False
    try:
        await mail_outbox.enqueue(
            session,
            message,
            kind=mail_outbox.KIND_REREGISTER_HELD,
            # Worth sending until the next held attempt could mail again.
            expires_at=now.timestamp() + MAIL_INTERVAL_S,
            node_id=node.node_id,
        )
    except mail_outbox.OutboxKeyError:
        logger.warning(
            "reregistration: the mail to the owner of %s was not queued: the outbox key is unusable", node.node_id
        )
        return False
    return True


async def registered(session: AsyncSession, node_id: str, now: datetime) -> None:
    """Close what the node's registration at `now` leaves behind: every unclosed
    approval of the node counts as used, so none outlives it, and its held
    attempts are cleared. When its owner was last mailed is kept."""
    await session.execute(
        update(NodeReregisterApproval)
        .where(NodeReregisterApproval.node_id == node_id, _unclosed())
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(NodeReregisterHold)
        .where(NodeReregisterHold.node_id == node_id)
        .values(last_held_at=None)
        .execution_options(synchronize_session=False)
    )
