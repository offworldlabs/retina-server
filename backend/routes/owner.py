"""The signed-in owner's own nodes: what they see of each, and what they may change.

Every route here is scoped to the caller's nodes and answers under the node_id,
which is theirs to see. A route about one node takes `Owned`, so a node somebody
else owns answers exactly as one that does not exist, and the check cannot be
left out of a route added later. services/owner_nodes.py builds what is shown,
services/owner_views.py and services/snr_series.py what is shown beyond it.

The routes that let a node register again take `VerifiedOwned` instead, which
is narrower: the owner who confirmed the node's address, not one an
administrator assigned (services/reregistration.py). Anyone else is answered
as `Owned` answers them.

Two answers name nodes by node_ref instead: the analytics map, keyed as the
public one is, and the archive, whose keys are the public archive's
(services/archive_access.py).

The claims addressed to the caller are about nodes that are not theirs yet, so
they name those by node_ref too, and say nothing else about them.

The app's push notifications are set up here as well: the device token of the
app session asking, the account's choice of node pushes, and a mute per node
(services/push_preferences.py).
"""

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from core import state
from core.auth import get_user_nodes, get_user_tenures
from core.nodes import Node
from core.users import User, UserSession, get_async_session, get_current_user
from routes.admin import AllowReregistration, check_held_key, log_reregistration
from routes.auth import _claim_mail_answer, _signed_in_session
from services import (
    accounts,
    claim_resend,
    owner_nodes,
    owner_views,
    performance_views,
    push_config,
    push_preferences,
    reregistration,
)
from services.archive_access import list_files, owner_scope, read_file
from services.node_rate_limits import registration_limiter
from services.snr_series import MAX_HOURS, snr_series_async
from services.tasks.aircraft_flush import owner_bytes

router = APIRouter(prefix="/api/auth/me", tags=["auth"])

#: The caller, for a route about all of their nodes. A dependency, as `Owned`
#: is, so a signed-out caller is 401 before any query value is looked at.
SignedIn = Annotated[dict, Depends(get_current_user)]

#: The account the auth_token cookie signs in, and the session asking, through
#: the check the session routes use (routes/auth.py). For the claims addressed
#: to an account, which an Access identity or the anonymous admin has no
#: address for.
CookieAccount = Annotated[tuple[User, UserSession], Depends(_signed_in_session)]


@dataclass(frozen=True)
class OwnedNode:
    """A node the caller owns, the caller, and when the node became theirs.

    `since` bounds every record of the node they are shown: what it recorded
    before then was its last owner's (core/auth.py, get_user_tenures).
    """

    node_id: str
    user: dict
    since: datetime


async def owned_node(request: Request, node_id: str) -> OwnedNode:
    """The caller and `node_id`, having established they own it.  404 if they do not.

    404 rather than 403, deliberately, and the same wording as a node that does
    not exist: the two answers differ only in confirming the id is real, node
    ids are guessable, and an id that resolves is already a hint about where a
    receiver is.  The per-node analytics route makes the same trade for the same
    reason.
    """
    user = await get_current_user(request)
    since = (await get_user_tenures(user["id"])).get(node_id)
    if since is None:
        raise HTTPException(status_code=404, detail="Node not found")
    return OwnedNode(node_id=node_id, user=user, since=since)


#: The `{node_id}` of a route about one node, once the caller is shown to own it.
Owned = Annotated[OwnedNode, Depends(owned_node)]


@dataclass(frozen=True)
class VerifiedOwnedNode:
    """A node whose verified owner is the caller, by the id its row holds, and the caller."""

    node_id: str
    user: dict


async def verified_owned_node(
    node_id: str, user: SignedIn, session: AsyncSession = Depends(get_async_session)
) -> VerifiedOwnedNode:
    """The caller and `node_id`, having established the caller is the node's
    verified owner. 404 otherwise, worded as owned_node's.

    Narrower than owned_node, which admits an owner an administrator assigned:
    that owner is shown the node, but only one who confirmed its address may
    let it register again (services/reregistration.py). The id is matched
    exactly against the node's row, and the row's is the one used.
    """
    node = await session.get(Node, node_id)
    if node is None or await reregistration.verified_owner(session, node.node_id) != user["id"]:
        raise HTTPException(status_code=404, detail="Node not found")
    return VerifiedOwnedNode(node_id=node.node_id, user=user)


#: The `{node_id}` of a route that lets a node register again, once the caller
#: is shown to be its verified owner.
VerifiedOwned = Annotated[VerifiedOwnedNode, Depends(verified_owned_node)]


async def _view(owned: OwnedNode) -> dict:
    """The node as the listing shows it, or 404 for one that changed hands since
    the check, as a release that loses that race answers."""
    mine = await get_user_nodes(owned.user["id"])
    if owned.node_id not in mine:
        raise HTTPException(status_code=404, detail="Node not found")
    [view] = await owner_nodes.views([owned.node_id], mine)
    return view


@router.get("/nodes")
async def my_nodes(request: Request):
    """The caller's own nodes, in full: private ones, true geometry and RF
    configuration included. services/owner_nodes.views says what each carries."""
    user = await get_current_user(request)
    mine = await get_user_nodes(user["id"])
    return await owner_nodes.views(mine, mine)


@router.get("/nodes/{node_id}")
async def my_node(owned: Owned):
    """One of the caller's nodes, as the listing has it."""
    return await _view(owned)


class NodeEdit(BaseModel):
    """What an owner may change about their node. A key left out is left alone."""

    # Strict, so neither "true" nor 1 is taken for a choice. Unknown keys are
    # refused rather than ignored: a misspelt one would otherwise answer 200
    # having changed nothing.
    model_config = ConfigDict(extra="forbid", strict=True)

    #: The owner's own name for the node. Null or blank clears it.
    name: str | None = None
    #: Whether the node is withheld from every public surface. The default is
    #: never applied: a key left out is not in model_fields_set, and is left alone.
    location_private: bool = False


class PushTokenRegistration(BaseModel):
    """The device the app session asking is to be reached on."""

    model_config = ConfigDict(extra="forbid", strict=True)

    #: The Expo push token, in Expo's own spelling.
    token: str = Field(max_length=255, pattern=r"^Expo(nent)?PushToken\[[^\]]+\]$")
    platform: Literal["ios", "android"]


class NotificationChange(BaseModel):
    """Which node pushes the account wants. A key left out, or null, is left alone."""

    # Strict and closed, as NodeEdit is.
    model_config = ConfigDict(extra="forbid", strict=True)

    node_offline: bool | None = None
    node_online: bool | None = None


class NotificationSettings(BaseModel):
    """The account's choice of node pushes, and whether this server sends any."""

    node_offline: bool
    node_online: bool
    #: False while push notifications are off for the whole deployment.
    push_enabled: bool


class NodeMute(BaseModel):
    """Whether the owner hears nothing about one node."""

    model_config = ConfigDict(extra="forbid", strict=True)

    muted: bool


@router.patch("/nodes/{node_id}")
async def edit_my_node(owned: Owned, body: NodeEdit):
    """Name the caller's node for themselves, or choose whether it is published,
    and answer with the node as it now is.

    The name is a label only its owner sees (core/nodes.py, NodeLabel); the
    name a node supplies, which is published, is left as it is. A refused name
    is 422 with the reason as the detail, for the console to show as it is.

    A node made private leaves every public surface that asks per request at
    once, the publication cache being dropped with the write, and the cached
    public payloads at their next rebuild.
    """
    given = body.model_fields_set
    if not given:
        raise HTTPException(status_code=422, detail="Nothing to change.")
    label = None
    if "name" in given:
        try:
            label = await owner_nodes.label_from(body.name)
        except owner_nodes.LabelRefused as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    await owner_nodes.edit(
        owned.node_id,
        owned.user["id"],
        rename="name" in given,
        label=label,
        private=body.location_private if "location_private" in given else None,
    )
    return await _view(owned)


@router.delete("/nodes/{node_id}/claim")
async def release_my_node(owned: Owned):
    """Hand a node back, so its next owner can claim it, remove a polled radar,
    or unlink a desktop.

    Guarded the same way every owner-scoped route here is, so a node somebody
    else owns answers exactly as one that does not exist. A polled radar is
    removed rather than handed back, since nothing can claim one afterwards.
    A desktop's data stops at once, and only the same account can link it again,
    to the same id and history.
    Deleting an account hands its nodes back the same way
    (services/accounts.py, release_owned_node).
    """
    if not await accounts.release_owned_node(owned.node_id, owned.user["id"]):
        # Owned a moment ago and not now: a release that raced another release,
        # or an administrator reassigning it. Either way it is gone, which is
        # what was asked for.
        raise HTTPException(status_code=404, detail="Node not found")
    return {"ok": True}


async def _still_verified_owner(session: AsyncSession, mine: VerifiedOwnedNode) -> None:
    """404, with the write rolled back, when the node is no longer the caller's.

    Read after the write, which holds SQLite's write lock from its first
    statement to the commit, so an assignment or a release landing since the
    check is seen, and none can land before the commit.
    """
    if await reregistration.verified_owner(session, mine.node_id) != mine.user["id"]:
        await session.rollback()
        raise HTTPException(status_code=404, detail="Node not found")


@router.get("/nodes/{node_id}/reregistration")
async def my_node_reregistration(mine: VerifiedOwned, session: AsyncSession = Depends(get_async_session)):
    """Whether the caller's node waits to register again, and the approval that
    would let it (services/reregistration.py, status)."""
    return await reregistration.status(session, mine.node_id, datetime.now(UTC))


@router.post("/nodes/{node_id}/reregistration", status_code=201)
async def allow_my_node_reregistration(
    mine: VerifiedOwned,
    body: AllowReregistration | None = None,
    session: AsyncSession = Depends(get_async_session),
):
    """Let the caller's node register again, once, until the approval expires,
    and answer with its status. An approval the node already has is replaced
    by this one, and the node's registration attempts start over. 409, and
    nothing changed, when the key of the held attempt is no longer the
    `held_key` sent."""
    now = datetime.now(UTC)
    by = mine.user["email"]
    approval = await reregistration.allow(session, mine.node_id, role="owner", user_id=mine.user["id"], by=by, now=now)
    await _still_verified_owner(session, mine)
    await check_held_key(session, approval, body)
    await session.commit()
    registration_limiter.refill(mine.node_id)
    log_reregistration(mine.node_id, role="owner", by=by, expires_at=approval.expires_at)
    return await reregistration.status(session, mine.node_id, now)


@router.delete("/nodes/{node_id}/reregistration")
async def cancel_my_node_reregistration(mine: VerifiedOwned, session: AsyncSession = Depends(get_async_session)):
    """Withdraw the approval for the caller's node to register again, whoever
    gave it, and answer with its status. With none to withdraw, nothing
    changes."""
    now = datetime.now(UTC)
    by = mine.user["email"]
    cancelled = await reregistration.cancel(session, mine.node_id, by=by, now=now)
    await _still_verified_owner(session, mine)
    await session.commit()
    if cancelled:
        log_reregistration(mine.node_id, role="owner", by=by, expires_at=None)
    return await reregistration.status(session, mine.node_id, now)


@router.get("/aircraft")
async def my_aircraft(request: Request):
    """The owner feed's current frame: aircraft and arcs from the caller's nodes.

    The snapshot /ws/aircraft/owner sends on connect, for a page that polls.
    Filtered from the unredacted frame, because the public feed drops a private
    node's single-node tracks, and a polled radar on probation counts as
    private, so its owner would find nothing of their own there.
    """
    user = await get_current_user(request)
    owned = set(await get_user_nodes(user["id"]))
    return Response(content=owner_bytes(state.latest_aircraft_json, owned), media_type="application/json")


# ── Claims waiting on the caller ─────────────────────────────────────────────


@router.get("/claims")
async def my_claims(account: CookieAccount, session: AsyncSession = Depends(get_async_session)):
    """The open claims addressed to the caller, at the address they have or one
    they retired: nodes that named them, are not theirs yet, and were not
    declined from that address.

    Each by node_ref, with the address it was given, and whether a link is out
    and until when. Nothing else about the node: what it is and where it is
    become the caller's to see once a link binds it.
    """
    user, _ = account
    return [
        {
            "node_ref": claim.node_ref,
            "email": claim.email,
            "pending": claim.expires_at is not None,
            "expires_at": claim.expires_at,
        }
        for claim in await claim_resend.open_claims_for(session, user, time.time())
    ]


@router.post("/claims/{node_ref}/resend", status_code=202)
async def resend_my_claim(
    node_ref: str, account: CookieAccount, response: Response, session: AsyncSession = Depends(get_async_session)
):
    """Send one of those claims' mail again, under the node resend's rules and
    against its allowance (services/claim_resend.py).

    A claim that is not open, or not addressed to the caller, is one 404, so
    another account's claim reads exactly as a node that does not exist.
    """
    user, _ = account
    outcome = await claim_resend.resend_for_account(session, user, node_ref, time.time())
    return _claim_mail_answer(response, outcome, not_found="Claim not found", owned="That node already has an owner")


# ── What the owner is shown beyond the node itself ───────────────────────────
#
# The ownership check is a dependency, and FastAPI resolves dependencies before
# it validates a route's own query values, so a node somebody else owns is the
# same 404 as an unknown one whatever is asked about it: a refused `limit`
# cannot tell the two apart either.
#
# The report, the history, the events, the SNR trend and the archive are each
# bounded by when the node became the caller's: a node that changes hands
# keeps what it recorded for its last owner, and it is shown to nobody else.


@router.get("/analytics")
async def my_analytics(user: SignedIn):
    """The analytics of every one of the caller's nodes that has any, keyed by
    node_ref, private ones included and nothing moved.

    On a worker thread, as is the per-node one below: on a cold cache the
    manager builds every node's summary under its lock, which the refresh task
    may be holding.
    """
    mine = await get_user_nodes(user["id"])
    return {"nodes": await asyncio.to_thread(owner_views.owner_summaries, mine)}


@router.get("/nodes/{node_id}/analytics")
async def my_node_analytics(owned: Owned):
    """The node's analytics with nothing moved, or null before it has any.

    `performance` is its published figures, null when no file holds only days of
    the caller's tenure.
    """
    summary = await asyncio.to_thread(owner_views.owner_summary, owned.node_id)
    if summary is None:
        return None
    return {**summary, "performance": performance_views.owner(owned.node_id, owned.since)}


@router.get("/nodes/{node_id}/report")
async def my_node_report(owned: Owned):
    """The node's last heartbeat report, or null if it has sent none since it
    became the caller's."""
    return await owner_views.latest_report(owned.node_id, since=owned.since)


@router.get("/nodes/{node_id}/config-history")
async def my_node_config_history(owned: Owned, limit: int = Query(50, ge=1, le=200)):
    """The node's configuration versions since it became the caller's, newest first."""
    return {"versions": await owner_views.config_history(owned.node_id, limit, since=owned.since)}


@router.get("/nodes/{node_id}/events")
async def my_node_events(owned: Owned, limit: int = Query(100, ge=1, le=500)):
    """The decisions recorded about the node since it became the caller's,
    newest first, each one's actor reduced to whose side it was on as the
    caller reads it."""
    return {"events": await owner_views.owner_events(owned.node_id, limit, owned.user["id"], since=owned.since)}


@router.get("/nodes/{node_id}/snr")
async def my_node_snr(owned: Owned, hours: int = Query(24, ge=1, le=MAX_HOURS)):
    """The node's detection SNR over the last `hours`, per 5-minute bucket,
    from when it became the caller's at the earliest."""
    return await snr_series_async(owned.node_id, hours, since=owned.since)


@router.get("/archive")
async def my_archive(
    user: SignedIn,
    date: str | None = Query(None, description="Date prefix, e.g. 2025/06/21"),
    node_ref: str | None = Query(None, description="Filter by node_ref"),
    limit: int = Query(50, ge=1, le=500, description="Page size"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
):
    """The public archive's listing over the caller's own nodes, private ones
    included, each from when it became theirs. A node_ref that is not theirs
    lists nothing, as an unknown one does."""
    scope = owner_scope(await get_user_tenures(user["id"]))
    return await list_files(scope, date=date, node_ref=node_ref, limit=limit, offset=offset)


@router.get("/archive/{key:path}")
async def my_archive_file(user: SignedIn, key: str):
    """One of the caller's archive files, as the public archive serves a file.

    A key that is not theirs, or was written before the node became theirs,
    is the public archive's 404 for a key it does not have. The read is
    blocking file I/O, so it runs on a worker thread.
    """
    scope = owner_scope(await get_user_tenures(user["id"]))
    return await asyncio.to_thread(read_file, scope, key)


# ── Push notifications ───────────────────────────────────────────────────────
#
# The 204s return nothing rather than a Response of their own, so a cookie the
# session check exchanged on the way in still reaches the browser.


@router.put("/push-token", status_code=204)
async def register_my_push_token(account: CookieAccount, body: PushTokenRegistration) -> None:
    """Reach the caller on this device: the session's one token, replacing any
    it had, and moved here from whichever session had it before.

    It lives as long as the session does, so signing out, a revocation, expiry
    and deleting the account all take it.
    """
    user, session = account
    try:
        stored = await push_preferences.register_token(str(user.id), session.id, body.token, body.platform)
    except push_preferences.TokenNotStored:
        raise HTTPException(
            status_code=503, detail="Push notifications are temporarily unavailable", headers={"Retry-After": "5"}
        ) from None
    if not stored:
        # Signed out, or deleted, while the request was on its way.
        raise HTTPException(status_code=401, detail="Not authenticated")


@router.delete("/push-token", status_code=204)
async def unregister_my_push_token(account: CookieAccount) -> None:
    """Stop reaching the caller on this device. Done already is done."""
    _, session = account
    await push_preferences.unregister_token(session.id)


def _settings(choice: push_preferences.Preferences) -> NotificationSettings:
    return NotificationSettings(
        node_offline=choice.node_offline, node_online=choice.node_online, push_enabled=push_config.enabled()
    )


@router.get("/notifications", response_model=NotificationSettings)
async def my_notifications(account: CookieAccount) -> NotificationSettings:
    """Which node pushes the caller gets: both, until they choose."""
    user, _ = account
    return _settings(await push_preferences.preferences(str(user.id)))


@router.patch("/notifications", response_model=NotificationSettings)
async def change_my_notifications(account: CookieAccount, body: NotificationChange) -> NotificationSettings:
    """Turn either node push on or off, and answer the choice as it now stands."""
    user, _ = account
    choice = await push_preferences.change_preferences(
        str(user.id), node_offline=body.node_offline, node_online=body.node_online
    )
    return _settings(choice)


@router.get("/nodes/{node_id}/notifications", response_model=NodeMute)
async def my_node_notifications(owned: Owned) -> NodeMute:
    """Whether the caller has muted the node."""
    return NodeMute(muted=await push_preferences.muted(owned.user["id"], owned.node_id))


@router.put("/nodes/{node_id}/notifications", response_model=NodeMute)
async def mute_my_node(owned: Owned, body: NodeMute) -> NodeMute:
    """Mute the node for the caller, or unmute it, and answer whether it is muted now.

    A mute is the caller's, and stays with them rather than the node: whoever
    owns it next is told as their own choices say.
    """
    return NodeMute(muted=await push_preferences.set_muted(owned.user["id"], owned.node_id, body.muted))
