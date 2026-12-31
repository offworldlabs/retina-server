"""An owner answering a computer that asks to be linked to their account: what
they are shown of it, and their yes or no.

The code is what the computer shows on its screen (core/node_links.py). Whoever
is signed in and types it is taken for the person sitting there, so what the
page says about the computer is only what that account may know: its own
desktops, by name, and of anybody else's nothing.

An answer is one conditional update, which is also its transaction's first
statement: it takes SQLite's write lock, so of two answers at once one finds the
request pending, and everything the answer rests on is read behind it and
stands until the commit. An answer refused after that is rolled back whole.

No `nodes` row is touched here. The computer registers with the approval later,
and a node it takes over runs on until then. What the approval relied on is
checked again there.
"""

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core import node_links, typed_codes
from core.node_links import APPROVED, APPROVED_S, DENIED, PENDING, NodeLinkRequest
from core.nodes import Node
from core.users import User, async_session_maker, parse_account_id
from services import desktops, owner_nodes
from services.desktops import MAX_DESKTOPS_PER_ACCOUNT, Held
from services.node_linking import USER_CODE_LETTERS
from services.node_rate_limits import link_code_limiter

Choice = Literal["new", "same", "replace"]


class LinkRefused(Exception):
    """An answer or a look turned away, with a message fit for the owner."""

    def __init__(self, status: int, code: str, message: str, *, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


@dataclass(frozen=True)
class Caller:
    """The signed-in account answering, and where from."""

    # In node_claims.user_id's spelling.
    user_id: str
    # What services.client_source.client_source made of the request.
    source: str


async def describe(typed: str, caller: Caller) -> dict[str, Any]:
    """The computer that shows the code `typed`, and which of the caller's
    desktops it can become. Raises LinkRefused."""
    now = time.time()
    code_hash = _spend_a_try(typed, caller)
    async with async_session_maker() as session:
        request = await session.scalar(_with_code(code_hash))
        if request is None or request.state != PENDING or request.expires_at < now:
            raise _not_open(request, caller, now)
        link_code_limiter.give_back(caller.user_id, caller.source)
        held = await desktops.held_by(session, caller.user_id)
        taken = await desktops.places_taken(session, caller.user_id, now=now)
        shown = await _shown(session, caller.user_id, [one for one in held if one.status != "blocked"])
    recognised = {one.desktop.node_id for one in held if one.desktop.machine_hash == request.machine_hash}
    return {
        "code": typed_codes.shown(typed_codes.normalised(typed)),
        "system": desktops.system_name(request.device_type),
        "device_type": request.device_type,
        "app_version": request.app_version,
        "requested_at": _iso(request.created_at),
        "expires_at": _iso(request.expires_at),
        "same_network": node_links.same_network(request.source_hash, node_links.source_hash(caller.source)),
        "recognised": [one for one in shown if one["node_id"] in recognised],
        "replaceable": [one for one in shown if one["node_id"] not in recognised],
        "blocked": desktops.machine_blocked(held, request.machine_hash),
        "limit": MAX_DESKTOPS_PER_ACCOUNT,
        "limit_reached": taken >= MAX_DESKTOPS_PER_ACCOUNT,
    }


async def approve(typed: str, caller: Caller, choice: Choice, node_id: str | None) -> None:
    """Link the computer that shows `typed`: as a new node, or as `node_id`, the
    caller's own on this computer (`same`) or on another (`replace`). Raises
    LinkRefused, the request then as it was."""
    now = time.time()
    async with async_session_maker() as session, session.begin():
        request = await _answer(
            session,
            typed,
            caller,
            now,
            state=APPROVED,
            expires_at=now + APPROVED_S,
            choice=choice,
            chosen_node_id=node_id,
        )
        held = await desktops.held_by(session, caller.user_id)
        if desktops.machine_blocked(held, request.machine_hash):
            raise LinkRefused(403, "node_blocked", "This computer was blocked by an administrator and can't be linked.")
        chosen = _chosen(held, request, choice, node_id)
        # A node of the account's that is running has its place already.
        if chosen is not None and chosen.linked and chosen.status != "retired":
            return
        # Besides this request, which the update above made one more approval.
        taken = await desktops.places_taken(session, caller.user_id, now=now, besides=request.device_hash)
        if taken >= MAX_DESKTOPS_PER_ACCOUNT:
            raise LinkRefused(
                403,
                "desktop_limit",
                f"An account can have up to {MAX_DESKTOPS_PER_ACCOUNT} computers. "
                "Unlink one you no longer use, then try again.",
            )


async def deny(typed: str, caller: Caller) -> None:
    """Turn the computer that shows `typed` away. Raises LinkRefused."""
    async with async_session_maker() as session, session.begin():
        await _answer(session, typed, caller, time.time(), state=DENIED)


async def _answer(session: AsyncSession, typed: str, caller: Caller, now: float, **answer: Any) -> NodeLinkRequest:
    """Write the caller's answer on the open request with this code and return
    the request, or raise LinkRefused. The first statement of its transaction."""
    code_hash = _spend_a_try(typed, caller)
    request = await session.scalar(
        update(NodeLinkRequest)
        .where(
            NodeLinkRequest.user_code_hash == code_hash,
            NodeLinkRequest.state == PENDING,
            NodeLinkRequest.expires_at >= now,
        )
        .values(answered_at=now, user_id=caller.user_id, **answer)
        .returning(NodeLinkRequest)
    )
    if request is None:
        raise _not_open(await session.scalar(_with_code(code_hash)), caller, now)
    link_code_limiter.give_back(caller.user_id, caller.source)
    # Deactivated or deleted since the session was looked up. A deletion takes
    # the account's requests with it, so none may name it afterwards.
    active = await session.scalar(select(User.is_active).where(User.id == parse_account_id(caller.user_id)))
    if not active:
        raise LinkRefused(401, "signed_out", "You are signed out. Sign in and try again.")
    return request


def _chosen(held: list[Held], request: NodeLinkRequest, choice: Choice, node_id: str | None) -> Held | None:
    """The desktop of the caller's the computer is to become, or None for a new
    one. Raises LinkRefused for a choice that isn't theirs to make."""
    if choice == "new":
        if node_id is None:
            return None
    else:
        for one in held:
            if one.desktop.node_id == node_id and one.status != "blocked":
                if choice == "replace" or one.desktop.machine_hash == request.machine_hash:
                    return one
    raise LinkRefused(
        409, "link_choice", "That choice is no longer possible. Load the page again and choose once more."
    )


def _with_code(code_hash: str) -> Select[tuple[NodeLinkRequest]]:
    return select(NodeLinkRequest).where(NodeLinkRequest.user_code_hash == code_hash)


def _spend_a_try(typed: str, caller: Caller) -> str:
    """The code's hash, having spent one of the caller's tries on it, or raise
    LinkRefused: with none left, whatever the code, and for what is no code."""
    wait_s = link_code_limiter.admit(caller.user_id, caller.source)
    if wait_s is not None:
        raise LinkRefused(
            429, "too_many_tries", "Too many wrong codes. Wait a few minutes, then try again.", retry_after_s=wait_s
        )
    code = typed_codes.normalised(typed)
    if len(code) != USER_CODE_LETTERS or not set(code) <= set(typed_codes.ALPHABET):
        raise _wrong_code()
    return node_links.user_code_hash(code)


def _not_open(request: NodeLinkRequest | None, caller: Caller, now: float) -> LinkRefused:
    """Why the request a code led to takes no answer. The try is given back for
    one that was a computer's: only a wrong code counts."""
    if request is None or request.expires_at < now:
        return _wrong_code()
    link_code_limiter.give_back(caller.user_id, caller.source)
    return LinkRefused(409, "link_answered", "This code has already been used. Get a new one on your computer.")


def _wrong_code() -> LinkRefused:
    return LinkRefused(
        404, "link_not_found", "That code is wrong or its time is up. Check it, or get a new one on your computer."
    )


async def _shown(session: AsyncSession, user_id: str, held: list[Held]) -> list[dict[str, Any]]:
    """These desktops as the owner's own list names them, the ones they
    unlinked by the label they had given them."""
    ids = [one.desktop.node_id for one in held]
    if not ids:
        return []
    listed = {view["node_id"]: view for view in await owner_nodes.views(ids, ids)}
    labels = await owner_nodes.labels_set_by(session, user_id, ids)
    seen = dict(
        (await session.execute(select(Node.node_id, Node.last_seen_at).where(Node.node_id.in_(ids)))).tuples().all()
    )
    return [
        {
            "node_id": one.desktop.node_id,
            "name": labels.get(one.desktop.node_id) or listed[one.desktop.node_id]["name"],
            "online": listed[one.desktop.node_id]["status"] == "active",
            "linked": one.linked,
            "last_seen_at": at.isoformat() if (at := seen[one.desktop.node_id]) is not None else None,
        }
        for one in held
    ]


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, UTC).isoformat()
