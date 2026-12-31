"""Admin-only API routes — user management, events, config."""

import asyncio
import concurrent.futures
import json
import logging
import os
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

# Dedicated executor for blocking admin operations so they never compete with
# the default thread pool used by frame processors.
_admin_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="admin-io")

import orjson
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import (
    CONFIG_LIVE_CACHE_TTL_S,
    EVENT_LOG_MAX,
    NODE_HEALTH_CHECK_INTERVAL_S,
    NODE_OFFLINE_THRESHOLD_S,
)
from core import state
from core.auth import create_magic_link_in, list_node_owners, sweep_magic_links, tenure_start
from core.node_ids import DESKTOP, POLLED_BLAH2, system_of
from core.nodes import Node, NodeClaim, NodeClaimChallenge, NodeReregisterApproval
from core.runtime_config import runtime_path, write_runtime_file
from core.task_registry import get_stale_tasks
from core.users import (
    User,
    accounts_by_id,
    async_session_maker,
    forwarding_address,
    get_async_session,
    normalise_email,
    parse_account_id,
    require_admin,
    user_to_dict,
)
from services import (
    account_email,
    desktop_unlink,
    fleet_data,
    fleet_history,
    fleet_issue_rules,
    fleet_mender,
    performance_views,
    reregistration,
)
from services.fleet import build_fleet
from services.node_claim_store import claim_status, read_owner, set_owner
from services.node_config import carrier_hz
from services.node_rate_limits import registration_limiter
from services.node_refs import owner_identity, ref_to_id_map
from services.node_report_store import all_reports
from services.tasks import multinode_identity

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/admin", tags=["admin"])

# ── Persistent event log ─────────────────────────────────────────────────────

_EVENTS_FILE = Path(__file__).resolve().parent.parent / "data" / "events.json"
_events: deque = deque(maxlen=EVENT_LOG_MAX)


def _load_events():
    """Load events from disk on startup."""
    if _EVENTS_FILE.exists():
        try:
            data = json.loads(_EVENTS_FILE.read_text())
            for ev in data:
                _events.append(ev)
        except Exception:
            logger.debug("could not load %s", _EVENTS_FILE, exc_info=True)


def _save_events():
    """Persist events to disk."""
    _EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _EVENTS_FILE.write_text(json.dumps(list(_events), default=str))


_load_events()


def log_event(category: str, message: str, severity: str = "info", meta: dict | None = None):
    _events.appendleft(
        {
            "ts": time.time(),
            "category": category,
            "message": message,
            "severity": severity,
            "meta": meta or {},
        }
    )
    # Persist every 10 events to avoid excessive I/O
    if len(_events) % 10 == 0:
        _save_events()


# ── Node health monitoring (auto-detect offline nodes) ───────────────────────

_OFFLINE_THRESHOLD_S = NODE_OFFLINE_THRESHOLD_S
_last_health_check = 0.0


def check_node_health():
    """Called periodically from background task to detect offline nodes."""
    global _last_health_check
    now = time.time()
    if now - _last_health_check < NODE_HEALTH_CHECK_INTERVAL_S:
        return
    _last_health_check = now

    with state.connected_nodes_lock:
        snapshot = list(state.connected_nodes.items())
    for node_id, info in snapshot:
        hb = info.get("last_heartbeat")
        if not hb:
            continue
        try:
            hb_time = datetime.fromisoformat(hb.replace("Z", "+00:00"))
            age_s = (datetime.now(timezone.utc) - hb_time).total_seconds()
        except Exception:
            continue
        if age_s > _OFFLINE_THRESHOLD_S and info.get("status") != "disconnected":
            with state.connected_nodes_lock:
                info["status"] = "disconnected"
            log_event(
                "node",
                f"Node {node_id} went offline (no heartbeat for {int(age_s)}s)",
                "warning",
                {"node_id": node_id, "age_s": int(age_s)},
            )


# ── Users ─────────────────────────────────────────────────────────────────────


def _admin_user(user: User, node_count: int) -> dict:
    """An account as the console's user pages show it: user_to_dict, whether
    the address was ever proved, and how many nodes the account owns."""
    return {**user_to_dict(user), "is_verified": user.is_verified, "node_count": node_count}


async def _account(session: AsyncSession, user_id: str) -> User:
    """The account `user_id` names. 404 for any id that is not an account's,
    malformed or not, as admin_set_node_owner answers one."""
    account_id = parse_account_id(user_id)
    account = None if account_id is None else await session.get(User, account_id)
    if account is None:
        raise HTTPException(404, "User not found")
    return account


# Far above any real table and inside every database's integer range, so an
# offset past it is a 422 rather than a driver overflow.
MAX_USER_OFFSET = 1_000_000_000


@router.get("/users")
async def list_users(
    request: Request,
    q: str = "",
    limit: int = Query(25, ge=1, le=200),
    offset: int = Query(0, ge=0, le=MAX_USER_OFFSET),
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """A page of accounts, newest first, and how many match in all.

    Every account, whether a redeemed link or an administrator connecting a
    radar to the address made it. `q` keeps the addresses that contain it, in
    any case, with `%` and `_` matched as themselves. created_at is filled in
    by the database to the second, so ties go by id and a page stays put.

    Nothing here sets is_superuser, and whatever a row holds there grants and
    refuses nothing: an administrator is a Cloudflare Access identity with no
    row (core.users.require_admin). An administrator can sign an account out
    and back in (deactivate, reactivate), send it a sign-in link, start a
    change of its address or delete it.
    """
    term = q.strip()
    matching = [User.email.icontains(term, autoescape=True)] if term else []
    total = await session.scalar(select(func.count()).select_from(User).where(*matching))
    page = (
        await session.scalars(
            select(User).where(*matching).order_by(User.created_at.desc(), User.id).limit(limit).offset(offset)
        )
    ).all()
    # One grouped query for the page rather than one per row.
    counts: dict[str | None, int] = {}
    if page:
        rows = await session.execute(
            select(NodeClaim.user_id, func.count())
            .where(NodeClaim.user_id.in_([str(user.id) for user in page]))
            .group_by(NodeClaim.user_id)
        )
        counts = {user_id: count for user_id, count in rows.tuples()}
    return {"users": [_admin_user(user, counts.get(str(user.id), 0)) for user in page], "total": total or 0}


@router.get("/users/{user_id}")
async def get_user(
    user_id: str,
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """One account, the nodes it owns, and the claims on other nodes that
    carry its address: in progress, expired or bounced, so a claim that is
    stuck can be read from the account's side."""
    account = await _account(session, user_id)
    email = normalise_email(account.email)
    owned = set(await session.scalars(select(NodeClaim.node_id).where(NodeClaim.user_id == str(account.id))))
    named = set(await session.scalars(select(NodeClaim.node_id).where(NodeClaim.email == email)))
    named |= set(await session.scalars(select(NodeClaimChallenge.node_id).where(NodeClaimChallenge.email == email)))
    now = time.time()
    return {
        "user": _admin_user(account, len(owned)),
        "nodes": await _admin_claims(session, sorted(owned), now),
        "claims": await _admin_claims(session, sorted(named - owned), now),
    }


@router.post("/users/{user_id}/sign-in-link", status_code=202)
async def send_sign_in_link(
    user_id: str,
    session: AsyncSession = Depends(get_async_session),
    admin=Depends(require_admin),
):
    """Mail the account a sign-in link, as its owner asking for one would.

    The same link, mail and outbox as the self-service route, but answered
    once the mail is queued: the caller is an administrator, so there is no
    address oracle to hide and they are told what happened. Mail that cannot
    leave is refused before a link is minted, as that route refuses it.

    The link goes to the address the account has as it is minted, read again
    under the write lock it is minted under, so a retired address is never
    mailed, as the self-service route forwards one (routes/auth.py,
    _mail_sign_in_link). A change of address confirmed meanwhile has either
    committed before that read, and the link goes to the new address, or waits
    for the link's commit and kills it with the rest of the old mailbox's links
    (services/account_email.py).

    409 for a deactivated account, and for an address that is another
    account's retired one: a link for it would sign that account in, so none
    is minted (core/auth.py, create_magic_link_in). 429 when the address
    already holds as many outstanding links as it may.
    """
    from routes.auth import queue_sign_in_mail, sign_in_landing

    account = await _account(session, user_id)
    if not account.is_active:
        raise HTTPException(409, "Account is deactivated")
    landing = sign_in_landing()
    now = time.time()
    async with async_session_maker() as db:
        async with db.begin():
            # The write lock, before the account is read again.
            await sweep_magic_links(db, account.email, now)
            current = await db.get(User, account.id)
            if current is None:
                raise HTTPException(404, "User not found")
            if not current.is_active:
                raise HTTPException(409, "Account is deactivated")
            email = normalise_email(current.email)
            # create_magic_link_in refuses this with the same None as the cap,
            # so it is told apart here, under the same lock.
            if await forwarding_address(db, email) is not None:
                raise HTTPException(409, "This address is another account's retired address")
            token = await create_magic_link_in(db, email, now=now)
    if token is None:
        raise HTTPException(429, "This address already holds the maximum number of outstanding sign-in links")
    if not await queue_sign_in_mail(email, token, landing + token, now):
        raise HTTPException(500, "Could not queue the sign-in mail")
    log_event(
        "user",
        f"Sign-in link queued for account {account.id}",
        "info",
        {"user_id": str(account.id), "by": admin["email"]},
    )
    return {"status": "queued", "email": email}


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, admin=Depends(require_admin)):
    """Delete an account as its owner deletes their own (services/accounts.py,
    delete_account): every node it owns handed back as its owner's release
    would, every session ended and its row gone. The core records it, naming
    the administrator. The answer says how many nodes this call handed back.

    404 for an id that is not an account's, malformed or not. 409 when claims
    kept binding nodes to it while it was being deleted: it is still there,
    still signs in and holds only those, and deleting it again finishes the job.
    """
    from core import sessions
    from services import accounts

    try:
        released = await accounts.delete_account(user_id, by=admin["email"])
    except sessions.AccountHoldsNodes:
        raise HTTPException(409, "A node was claimed for this account while it was being deleted. Try again.") from None
    if released is None:
        raise HTTPException(404, "User not found")
    return {"ok": True, "released": released}


@router.post("/users/{user_id}/deactivate")
async def deactivate_user(user_id: str, admin=Depends(require_admin)):
    """Shut an account out: no link signs it in again, and every cookie it holds stops working.

    The flag, the deletion of its sessions and the retirement of its JWT
    cookies from before sessions are one transaction
    (core.sessions.deactivate_account), so no request that starts after this
    answers is still signed in as it. The nodes it owns stay its own.

    404 for an id that is not an account's, malformed or not, as
    admin_set_node_owner answers one.
    """
    from core import sessions

    account = await sessions.deactivate_account(user_id)
    if account is None:
        raise HTTPException(404, "User not found")
    log_event(
        "user",
        f"Account {account.id} deactivated",
        "warning",
        {"user_id": str(account.id), "by": admin["email"]},
    )
    return user_to_dict(account)


@router.post("/users/{user_id}/reactivate")
async def reactivate_user(user_id: str, admin=Depends(require_admin)):
    """Let a deactivated account sign in again, by a new link.

    Nothing it held comes back. The sessions deactivation ended stay ended and
    its JWT cookies stay retired, so the person signs in afresh.
    """
    from core import sessions

    account = await sessions.reactivate_account(user_id)
    if account is None:
        raise HTTPException(404, "User not found")
    log_event(
        "user",
        f"Account {account.id} reactivated",
        "info",
        {"user_id": str(account.id), "by": admin["email"]},
    )
    return user_to_dict(account)


class AddressChange(BaseModel):
    email: str


@router.post("/users/{user_id}/email", status_code=202)
async def change_user_address(user_id: str, body: AddressChange, admin=Depends(require_admin)):
    """Start a change of address for an account whose owner lost theirs.

    The same change the account can ask for itself (services/account_email.py),
    with the same rules and limits: a link goes to the new address, and the
    address changes when that link is opened, so the account only ever moves
    to an address somebody has shown they read.

    404 for an id that is not an account's, malformed or not, as
    deactivate_user answers one. 409 with the reason for a deactivated
    account, whose address does not change until it is reactivated.
    """
    try:
        requested = await account_email.request_change(user_id, body.email)
    except account_email.Refused as refused:
        headers = {"Retry-After": str(refused.retry_after_s)} if refused.retry_after_s is not None else None
        raise HTTPException(refused.status_code, refused.detail, headers=headers) from None
    log_event(
        "user",
        f"Address change for account {requested.user_id} sent to the new address",
        "info",
        {"user_id": requested.user_id, "by": admin["email"]},
    )
    return {"status": "sent", "email": requested.email}


# ── Node ownership (admin override) ──────────────────────────────────────────


class NodeOwnerUpdate(BaseModel):
    user_id: str | None = None


@router.get("/node-owners")
async def admin_list_node_owners(
    request: Request,
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """Return {node_id: {user_id, email, name}} for every owned node."""
    owners = await list_node_owners()
    # Build users map in one DB query rather than N per-user lookups.
    all_users_result = await session.execute(select(User))
    users_map = {str(u.id): u for u in all_users_result.scalars().all()}
    result = {}
    for nid, uid in owners.items():
        u = users_map.get(uid)
        result[nid] = {
            "user_id": uid,
            "email": u.email if u else None,
            "name": u.name if u else None,
        }
    return result


@router.get("/fleet")
async def admin_fleet(
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """One row per node across the registry and the Mender mirror, with the mirror's age and why it is stale."""
    return await build_fleet(session, datetime.now(timezone.utc))


@router.get("/fleet/performance")
async def admin_fleet_performance(_admin=Depends(require_admin)):
    """A row per node with a performance file, under its raw node_id: rankable files first by S_n, then the rest."""
    return performance_views.fleet()


@router.get("/fleet/performance/{node_id}")
async def admin_fleet_node_performance(node_id: str, _admin=Depends(require_admin)):
    """One node's block as an owner reads it, bearing included, public or private.  404 with no file."""
    block = performance_views.fleet_node(node_id)
    if block is None:
        raise HTTPException(404, "No performance file for this node")
    return block


class FleetDataUpdate(BaseModel):
    """The fields to set on a node. One left out is left as it is; an empty
    one is cleared."""

    model_config = ConfigDict(extra="forbid")

    system_name: str | None = None
    owner: str | None = None
    contact: str | None = None
    type: str | None = None
    note: str | None = None
    connection: str | None = None
    ram_gb: str | None = None
    est_power_w: str | None = None
    country: str | None = None
    state: str | None = None
    city: str | None = None


@router.get("/fleet-data")
async def admin_fleet_data(_admin=Depends(require_admin)):
    """What operators have written down about each node, keyed by node_id, with the types a node may be."""
    try:
        nodes = fleet_data.all_nodes()
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet data file is unreadable: %s", error)
        raise HTTPException(500, "The fleet data file is unreadable") from error
    return {"nodes": nodes, "types": list(fleet_data.NODE_TYPES)}


@router.get("/fleet-history")
async def admin_fleet_history(_admin=Depends(require_admin)):
    """The fleet day by day: each node's state and figures, and the releases that went out, oldest first."""
    try:
        return fleet_data.history()
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet history file is unreadable: %s", error)
        raise HTTPException(500, "The fleet history file is unreadable") from error


@router.post("/fleet-history/record")
async def admin_record_fleet_history(
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """Bring today's record up to date: the fleet as it stands now, under today's UTC date.

    The hourly task does the same on its own; this is the page's Refresh, for not waiting out the hour.
    """
    now = datetime.now(timezone.utc)
    try:
        day = await fleet_history.record(session, now, now.date().isoformat())
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet history file is unreadable: %s", error)
        raise HTTPException(500, "The fleet history file is unreadable") from error
    return {"date": day["date"], "nodes": len(day["nodes"])}


@router.post("/fleet-history/import")
async def admin_import_fleet_history(request: Request, _admin=Depends(require_admin)):
    """Lay a history kept elsewhere under the one on file: days the server has no record of are added, and what it
    recorded itself is kept. For bringing in the days from before the server kept its own. The body is a history as
    GET /fleet-history gives one."""
    try:
        result = fleet_data.import_history(await request.json())
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet history file is unreadable: %s", error)
        raise HTTPException(500, "The fleet history file is unreadable") from error
    log_event("fleet", "Fleet history imported", "info", result)
    return result


@router.post("/fleet-issues/import")
async def admin_import_fleet_issues(request: Request, _admin=Depends(require_admin)):
    """Bring in issues kept elsewhere, with their rules, levels and categories: an issue already on file is left as
    it is, and the rest are added. The body is what GET /fleet-issues gives."""
    try:
        result = fleet_data.import_issues(await request.json())
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet issues file is unreadable: %s", error)
        raise HTTPException(500, "The fleet issues file is unreadable") from error
    log_event("fleet", "Fleet issues imported", "info", result)
    return result


@router.post("/fleet-issues/sync")
async def admin_sync_fleet_check(
    request: Request,
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """Bring the issues in line with one run of the fleet check, which finds what the server cannot (Mender,
    Cloudflare): its new issues are opened, the ones it still has are kept going, and the ones it no longer has are
    closed. The kinds the server judges itself, on the nodes it hears from, are left to the daily check. The body is
    the run: its date and every issue it has open, and under `mender`, where it has one, a batch of what Mender knows
    about each device (as POST /api/admin/fleet-mender takes)."""
    fleet = await build_fleet(session, datetime.now(timezone.utc))
    heard = {
        row.get("node_id")
        for row in fleet["rows"]
        if row.get("node_id") and row.get("status") != "retired" and row.get("presence") != "mender_only"
    }
    try:
        # A body that is not JSON is refused like any other that is not a run:
        # json.JSONDecodeError is a ValueError.
        document = await request.json()
        # The run may bring what it read from Mender about each device. Stored
        # with the issues or not at all: nothing is committed until both hold.
        devices = document.get("mender") if isinstance(document, dict) else None
        stored = await fleet_mender.store(session, devices, datetime.now(timezone.utc)) if devices is not None else None
        result = fleet_data.sync_check(
            document,
            lambda node_id, kind: kind in fleet_issue_rules.JUDGED_HERE and node_id in heard,
        )
    except ValueError as error:
        await session.rollback()
        raise HTTPException(422, str(error)) from error
    except fleet_data.FleetDataUnreadable as error:
        await session.rollback()
        logger.error("fleet issues file is unreadable: %s", error)
        raise HTTPException(500, "The fleet issues file is unreadable") from error
    if stored is not None:
        await session.commit()
        result = result | {"mender": stored["stored"], "mender_rejected": len(stored["rejected"])}
    log_event("fleet", "Fleet check synced", "info", result)
    return result


@router.get("/fleet-mender")
async def admin_fleet_mender(
    limit: int = Query(fleet_mender.MAX_PAGE, ge=1, le=fleet_mender.MAX_PAGE),
    offset: int = Query(0, ge=0),
    sort: str = "node_id",
    order: str = "asc",
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """What Mender knows about each device, a page at a time, sorted in the database by the column asked for, with
    how many devices there are and when the last one was reported."""
    try:
        return await fleet_mender.page(session, limit=limit, offset=offset, sort=sort, descending=order == "desc")
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.post("/fleet-mender")
async def admin_store_fleet_mender(
    request: Request,
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """Store one batch of what Mender knows about its devices: the same body a sender posts with a token at
    /api/internal/fleet/mender. Only the devices it names are changed."""
    try:
        result = await fleet_mender.store(session, await request.json(), datetime.now(timezone.utc))
    except ValueError as error:
        await session.rollback()
        raise HTTPException(422, str(error)) from error
    await session.commit()
    log_event(
        "fleet",
        "Mender fleet data stored",
        "info",
        {"stored": result["stored"], "unchanged": result["unchanged"], "rejected": len(result["rejected"])},
    )
    return result


@router.get("/fleet-issues")
async def admin_fleet_issues(_admin=Depends(require_admin)):
    """What went wrong on each node and the follow-up to it, as the fleet check recorded it."""
    try:
        return fleet_data.issues()
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet issues file is unreadable: %s", error)
        raise HTTPException(500, "The fleet issues file is unreadable") from error


class FleetIssueUpdate(BaseModel):
    """What to set on an issue. One left out is left as it is; an empty
    follow-up is cleared."""

    model_config = ConfigDict(extra="forbid")

    follow_up: str | None = None
    severity: str | None = None
    status: str | None = None
    known: bool | None = None


@router.put("/fleet-issues/{issue_id}")
async def admin_update_fleet_issue(issue_id: str, body: FleetIssueUpdate, admin=Depends(require_admin)):
    """Set the follow-up, severity, status or known mark on one issue. Touches the fleet issues file and nothing else."""
    fields = body.model_dump(exclude_unset=True)
    try:
        issue = fleet_data.update_issue(issue_id, fields, admin.get("email"))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, "No such issue") from error
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet issues file is unreadable: %s", error)
        raise HTTPException(500, "The fleet issues file is unreadable") from error
    log_event("fleet", f"Fleet issue edited: {issue_id}", "info", {"issue_id": issue_id, "fields": sorted(fields)})
    return {"issue": issue}


@router.put("/fleet-data/{node_id}")
async def admin_update_fleet_data(node_id: str, body: FleetDataUpdate, admin=Depends(require_admin)):
    """Set the fields sent on one node's entry. Touches the fleet data file and nothing else."""
    fields = body.model_dump(exclude_unset=True)
    try:
        entry = fleet_data.update_node(node_id, fields, admin.get("email"))
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except fleet_data.FleetDataUnreadable as error:
        logger.error("fleet data file is unreadable: %s", error)
        raise HTTPException(500, "The fleet data file is unreadable") from error
    log_event("fleet", f"Fleet data edited for {node_id}", "info", {"node_id": node_id, "fields": sorted(fields)})
    return {"node_id": node_id, "entry": entry}


async def _admin_claims(session: AsyncSession, node_ids: list[str], now: float) -> list[dict]:
    """Each node's claim as an administrator reads it, in the order given.

    `status` is what the node itself is told (node_claim_store.claim_status);
    the rest is what it is derived from, the challenge included whether or not
    it has expired, and who the owner is. `owned_since` is when the owner took
    the node as their own routes bound it (core/auth.py, tenure_start), not
    the column of that name, which code that does not know it leaves empty or
    another owner's.
    """
    if not node_ids:
        return []
    claims = {c.node_id: c for c in await session.scalars(select(NodeClaim).where(NodeClaim.node_id.in_(node_ids)))}
    challenges = {
        c.node_id: c
        for c in await session.scalars(select(NodeClaimChallenge).where(NodeClaimChallenge.node_id.in_(node_ids)))
    }
    owners = await accounts_by_id(session, [c.user_id for c in claims.values() if c.user_id is not None])
    result = []
    for node_id in node_ids:
        claim, challenge = claims.get(node_id), challenges.get(node_id)
        owner = None
        since = None
        if claim is not None and claim.user_id is not None:
            account = owners.get(claim.user_id)
            owner = {
                "user_id": claim.user_id,
                "email": account.email if account else None,
                "name": account.name if account else None,
            }
            since = tenure_start(claim.user_id, claim.owned_since, claim.owned_since_user_id, claim.updated_at)
        result.append(
            {
                "node_id": node_id,
                "node_ref": owner_identity(node_id),
                "status": (await claim_status(session, node_id, now)).state,
                "owner": owner,
                "email": claim.email if claim else None,
                "verified": bool(claim and claim.verified),
                "undeliverable": bool(claim and claim.undeliverable),
                "updated_at": claim.updated_at.timestamp() if claim and claim.updated_at else None,
                "owned_since": since.timestamp() if since else None,
                "challenge": None
                if challenge is None
                else {
                    "email": challenge.email,
                    "created_at": challenge.created_at,
                    "expires_at": challenge.expires_at,
                    "expired": challenge.expires_at <= now,
                },
            }
        )
    return result


@router.get("/nodes/{node_id}/claim")
async def admin_node_claim(
    node_id: str,
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """A node's owner, the address it was claimed with and its pending
    challenge, which is what a stuck or bounced claim is diagnosed from.
    404 for a node that never came through registration."""
    if await session.get(Node, node_id) is None:
        raise HTTPException(404, "Node not found")
    [claim] = await _admin_claims(session, [node_id], time.time())
    return claim


@router.get("/node-reports")
async def admin_node_reports(
    request: Request,
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """Each v1 node's own account of itself, from its last heartbeat.

    Administrators only: it is keyed by node_id, and `errors` carries
    node-internal detail. Untrusted, and read by nothing that judges whether a
    node is working.
    """
    return await all_reports(session)


@router.put("/nodes/{node_id}/owner")
async def admin_set_node_owner(
    node_id: str,
    body: NodeOwnerUpdate,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
    admin=Depends(require_admin),
):
    """Assign or clear node ownership. Pass user_id=null to unassign.

    Only a registered node can have an owner, so an id that never came through
    v1 registration is 404 whichever way the call goes. This route is behind
    require_admin, whose caller can already list every node, so the answer
    tells them nothing new.
    """
    node = await session.get(Node, node_id)
    if node is None:
        raise HTTPException(404, "Node not found")
    if body.user_id is None and system_of(node_id) == POLLED_BLAH2 and node.status == "active":
        # Nothing can claim a polled radar afterwards, and the poller would
        # carry on polling it with nobody to answer for it.
        raise HTTPException(409, f"{node_id} is a polled radar: reassign it, or have its owner remove it")
    if system_of(node_id) == DESKTOP:
        # Whatever is decided here, the account that unlinked it cannot take it
        # back afterwards. First, as a write: its owner cannot link it again
        # between the check under it and the change.
        await desktop_unlink.forget_release(session, node_id)
        await session.refresh(node)
        if body.user_id is None and node.status == "active":
            # It would run on with nobody to answer for it.
            raise HTTPException(409, f"{node_id} is a desktop node: reassign it, or have its owner unlink it")
    user_id = None
    if body.user_id is not None:
        account_id = parse_account_id(body.user_id)
        user = None if account_id is None else await session.get(User, account_id)
        if not user:
            raise HTTPException(404, "User not found")
        # The account's own id, not the spelling sent: node_claims is matched
        # against it exactly, so an upper-case or undashed id would bind an
        # owner that no read by account ever finds.
        user_id = str(user.id)
    # The checks above and the write in one transaction. A changed owner takes
    # the address and any pending challenge with it; set_owner says why.
    previous = await read_owner(session, node_id)
    await set_owner(session, node_id, user_id)
    await session.commit()
    log_event(
        "user",
        f"Node {node_id} owner set to {user_id or '(unassigned)'}",
        "info",
        {"node_id": node_id, "user_id": user_id, "previous_user_id": previous, "by": admin["email"]},
    )
    return {"ok": True, "node_id": node_id, "user_id": user_id}


# ── Registering a node again ─────────────────────────────────────────────────


def log_reregistration(node_id: str, *, role: str, by: str, expires_at: datetime | None) -> None:
    """Record that `by`, as the node's owner or an administrator (`role`),
    allowed the node to register again until `expires_at`, or withdrew that
    approval (None). The owner's routes record theirs here too. `by` is an
    owner's account id, or an administrator's Access identity."""
    if expires_at is None:
        message, until = f"Re-registration approval for {node_id} cancelled by {role}", None
    else:
        message = f"Re-registration of {node_id} allowed by {role} until {expires_at.isoformat(timespec='seconds')}"
        until = expires_at.timestamp()
    log_event("node", message, "info", {"node_id": node_id, "role": role, "by": by, "expires_at": until})


class AllowReregistration(BaseModel):
    """The optional body of an approval, the owner's or an administrator's.
    Without one, or with `held_key` left out, whatever attempt is held now is
    the one allowed."""

    model_config = ConfigDict(extra="forbid")

    #: The status's `held_key` as the page showed it, null included.
    held_key: str | None = None


async def check_held_key(
    session: AsyncSession, approval: NodeReregisterApproval, body: AllowReregistration | None
) -> None:
    """409, with the write rolled back, when the approval was tied to another
    key than the page showed. The owner's route checks its own here too."""
    if body is None or "held_key" not in body.model_fields_set or body.held_key == approval.key_fingerprint:
        return
    await session.rollback()
    raise HTTPException(409, "This node has tried to register again since the page was loaded.")


async def _registered_id(session: AsyncSession, node_id: str) -> str:
    """The node's id as its row holds it. 404 for one that never came through registration."""
    node = await session.get(Node, node_id)
    if node is None:
        raise HTTPException(404, "Node not found")
    return node.node_id


@router.get("/nodes/{node_id}/reregistration")
async def admin_node_reregistration(
    node_id: str,
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """Whether a node waits to register again, and the approval that would let
    it, as its owner sees them (services/reregistration.py, status)."""
    node_id = await _registered_id(session, node_id)
    return await reregistration.status(session, node_id, datetime.now(timezone.utc))


@router.post("/nodes/{node_id}/reregistration", status_code=201)
async def admin_allow_node_reregistration(
    node_id: str,
    body: AllowReregistration | None = None,
    session: AsyncSession = Depends(get_async_session),
    admin=Depends(require_admin),
):
    """Let a registered node register again, once, until the approval expires,
    whoever owns it, and answer with its status. An approval the node already
    has, its owner's included, is replaced by this one, and its registration
    attempts start over. 409, and nothing changed, when the key of the held
    attempt is no longer the `held_key` sent."""
    node_id = await _registered_id(session, node_id)
    now = datetime.now(timezone.utc)
    approval = await reregistration.allow(
        session, node_id, role="admin", user_id=admin.get("id"), by=admin["email"], now=now
    )
    await check_held_key(session, approval, body)
    await session.commit()
    registration_limiter.refill(node_id)
    log_reregistration(node_id, role="admin", by=admin["email"], expires_at=approval.expires_at)
    return await reregistration.status(session, node_id, now)


@router.delete("/nodes/{node_id}/reregistration")
async def admin_cancel_node_reregistration(
    node_id: str,
    session: AsyncSession = Depends(get_async_session),
    admin=Depends(require_admin),
):
    """Withdraw a node's approval to register again, whoever gave it, and
    answer with its status. With none to withdraw, nothing changes."""
    node_id = await _registered_id(session, node_id)
    now = datetime.now(timezone.utc)
    cancelled = await reregistration.cancel(session, node_id, by=admin["email"], now=now)
    await session.commit()
    if cancelled:
        log_reregistration(node_id, role="admin", by=admin["email"], expires_at=None)
    return await reregistration.status(session, node_id, now)


@router.get("/node-refs")
async def admin_list_node_refs(_admin=Depends(require_admin)):
    """Return {node_ref: node_id} for the whole fleet.

    The one route that serves the mapping publication exists to withhold (D16),
    which is why it is gated on require_admin rather than on a session, and why
    it is the far side of the boundary from the leaderboard below, which any
    caller may read. The admin pages are built on the public,
    ref-keyed feeds, so this is what lets them name a node to an operator, join
    the node_id-keyed admin routes beside it, and link to the node's own site —
    which is named after the node_id, not the ref.

    AUTH_ALLOW_ANONYMOUS_ADMIN makes require_admin admit every caller, which
    publishes this mapping wholesale. No deployed environment sets it; only
    docker-compose.local.yml does, so treat a laptop's console as publishing the
    whole boundary rather than just this route.
    """
    with state.connected_nodes_lock:
        connected = list(state.connected_nodes)
    return ref_to_id_map(connected)


@router.get("/node-contacts")
async def admin_list_node_contacts(
    session: AsyncSession = Depends(get_async_session),
    _admin=Depends(require_admin),
):
    """Return {node_id: {first_name, last_name, email, phone, country, updated_at}} for every node that reported any.

    The one route that serves these. They are kept off the node and analytics
    payloads the map and dashboard poll broadly, so personal data has a single
    door rather than riding every refresh.
    """
    from services.node_contact_store import list_contacts

    return await list_contacts(session)


@router.delete("/nodes/{node_id}/contact")
async def admin_delete_node_contact(
    node_id: str,
    session: AsyncSession = Depends(get_async_session),
    admin=Depends(require_admin),
):
    """Erase a node's contact details. The path that exists so erasure does not need the database."""
    from services.node_contact_store import delete_contact

    deleted = await delete_contact(session, node_id)
    await session.commit()
    if deleted:
        log_event(
            "user",
            f"Contact details cleared for node {node_id}",
            "info",
            {"node_id": node_id, "by": admin["email"]},
        )
    return {"ok": True, "node_id": node_id, "deleted": deleted}


# ── Node retirement ───────────────────────────────────────────────────────────


@router.get("/nodes/stale")
async def admin_list_stale_nodes(_admin=Depends(require_admin)):
    """Per-node state held for nodes that are no longer in the fleet.

    Nothing removes a node automatically, so decommissioned, renamed, or
    superseded receivers accumulate here and are paid for on every analytics
    pass and snapshot write.  See services.node_retirement.
    """
    from services import node_retirement

    stale = node_retirement.stale_node_ids()
    return {"stale_nodes": stale, "count": len(stale), "live_nodes": len(node_retirement.live_node_ids())}


@router.delete("/nodes/{node_id}/state")
async def admin_retire_node(
    node_id: str,
    force: bool = False,
    session: AsyncSession = Depends(get_async_session),
    admin=Depends(require_admin),
):
    """Forget a node: fleet registry, analytics, coverage files, custody
    chain, reputation, the cached pipeline and its owner's contact details.

    Irreversible — the coverage polygon represents observation time that cannot
    be recreated.  Refuses a currently-connected node with 409 unless
    force=true, since the next registration would undo it anyway.  force=true
    is itself refused with 403 for a node id outside the configured
    NODE_FORCE_RETIRE_PREFIXES allowlist, when one is set.  Either refusal
    leaves the contact where it was.

    The report says whether a contact was erased (``contact_erased``).  One the
    database would not erase leaves the node retired all the same, and the
    answer is 207 with ``contact_error`` beside it, so the administrator knows
    to finish with DELETE /nodes/{node_id}/contact.
    """
    from services import node_retirement

    try:
        report = node_retirement.retire_node(node_id, force=force)
    except node_retirement.NodeStillConnected as exc:
        raise HTTPException(409, f"Node {node_id} is connected; pass force=true to retire it anyway") from exc
    except node_retirement.ForceRetireNotAllowed as exc:
        raise HTTPException(
            403,
            f"force=true is restricted to node ids starting with {', '.join(exc.prefixes)}",
        ) from exc
    kept = await node_retirement.erase_contacts(session, [report])
    log_event(
        "node",
        f"Retired node state for {node_id}" + (", but its contact details were not erased" if kept else ""),
        "error" if kept else "warning",
        {"node_id": node_id, "by": admin["email"], "report": report},
    )
    if kept:
        # Not a 500: the retirement went through and cannot be undone, and a
        # caller reading only the status would take it for one that did not.
        return JSONResponse(status_code=207, content=report)
    return report


@router.post("/nodes/retire-stale")
async def admin_retire_stale_nodes(
    session: AsyncSession = Depends(get_async_session),
    admin=Depends(require_admin),
):
    """Retire every node held in state but absent from the fleet, and erase
    the contact details of each one retired; a skipped or failed node keeps
    its own."""
    from services import node_retirement

    result = node_retirement.retire_stale_nodes()
    kept = await node_retirement.erase_contacts(session, result["retired"])
    # Skipped and failed nodes go in the event too. Recording only the retired
    # ids would show a clean sweep in the log while the accumulation the
    # operator ran it to clear is still there, with nothing saying why.
    message = (
        f"Retired {result['count']} stale node(s), skipped {len(result['skipped'])}, failed {len(result['failed'])}"
    )
    log_event(
        "node",
        message + (f", contact details of {len(kept)} not erased" if kept else ""),
        "error" if result["failed"] or kept else "warning",
        {
            "by": admin["email"],
            "nodes": [r["node_id"] for r in result["retired"]],
            "skipped": [r["node_id"] for r in result["skipped"]],
            "failed": [r["node_id"] for r in result["failed"]],
            "contact_not_erased": kept,
        },
    )
    if result["failed"] or kept:
        # The sweep keeps going past a failure, so the status code is the only
        # thing telling a caller driving this by exit status that anything went
        # wrong. 500 when nothing was retired at all, since that is a sweep
        # that did not work; 207 when some went and some did not, so a partial
        # result reads as neither success nor total failure. A node retired
        # with its contact left behind is partial too. The body is the full
        # result either way, so no record is lost.
        return JSONResponse(status_code=500 if not result["retired"] else 207, content=result)
    return result


# ── Events ────────────────────────────────────────────────────────────────────


@router.get("/events")
async def list_events(limit: int = 200, user_id: str | None = None, _admin=Depends(require_admin)):
    """The event log, newest first. With `user_id`, only the events about that
    account: naming it as the account acted on, as the owner a node had before
    an assignment, or as the owner who let a node register again or withdrew
    that. Filtered before `limit` is applied."""
    events = list(_events)
    if user_id is not None:
        # Any spelling of an account's id, as the user routes take; recorded ids are canonical.
        account_id = parse_account_id(user_id)
        if account_id is not None:
            user_id = str(account_id)
        events = [e for e in events if _names_account(e, user_id)]
    return events[:limit]


def _names_account(event: dict, user_id: str) -> bool:
    meta = event.get("meta") or {}
    # The one `by` that is an account (log_reregistration). Any other is an
    # administrator's Access identity, and the event is not about them.
    owner = meta.get("by") if meta.get("role") == "owner" else None
    return user_id in (meta.get("user_id"), meta.get("previous_user_id"), owner)


# ── Config ────────────────────────────────────────────────────────────────────

_CONFIG_DIR = Path(__file__).resolve().parent.parent / "data" / "config_history"


@router.get("/config/nodes")
async def get_node_config(_admin=Depends(require_admin)):
    global _nodes_config_cache
    fp = runtime_path("nodes_config.json")
    if fp.exists():
        return Response(content=fp.read_bytes(), media_type="application/json")
    # Live fallback with TTL cache — iterating 1000 nodes is O(n)
    now = time.time()
    if _nodes_config_cache is not None and now - _nodes_config_cache[0] < _CONFIG_LIVE_CACHE_TTL:
        return Response(content=_nodes_config_cache[1], media_type="application/json")
    nodes_cfg = {}
    with state.connected_nodes_lock:
        _nodes_items = list(state.connected_nodes.items())
    for nid, info in _nodes_items:
        cfg = info.get("config", {})
        nodes_cfg[nid] = {
            "name": cfg.get("name", nid),
            "frequency": carrier_hz(cfg),
            "rx_lat": cfg.get("rx_lat"),
            "rx_lon": cfg.get("rx_lon"),
            "tx_lat": cfg.get("tx_lat"),
            "tx_lon": cfg.get("tx_lon"),
            "status": info.get("status"),
        }
    result_bytes = orjson.dumps({"_source": "live", "nodes": nodes_cfg, "total": len(nodes_cfg)})
    _nodes_config_cache = (now, result_bytes)
    return Response(content=result_bytes, media_type="application/json")


@router.get("/config/towers")
async def get_tower_config(_admin=Depends(require_admin)):
    """A live view of the transmitters the connected nodes are illuminated by.

    One response shape now: ``{"_source": "live", "towers": ...}``, derived from
    what nodes report over TCP. The overlay-file half of this endpoint went with
    the monolith's tower stack — ranking config lives in tower-finder-service,
    which owns its own copy and serves it at ``/api/config`` on every vhost. What
    is left is monolith-owned data with no equivalent there, so it stays.

    ``_source`` is still sent, and callers should still branch on it (the
    dashboard's ConfigPage does): dropping the key would break them for no gain,
    and the file shape may yet come back from the service side.
    """
    global _towers_config_cache
    # Live view with TTL cache
    now = time.time()
    if _towers_config_cache is not None and now - _towers_config_cache[0] < _CONFIG_LIVE_CACHE_TTL:
        return Response(content=_towers_config_cache[1], media_type="application/json")
    towers = {}
    with state.connected_nodes_lock:
        _tower_items = list(state.connected_nodes.items())
    for nid, info in _tower_items:
        cfg = info.get("config", {})
        tx_lat = cfg.get("tx_lat")
        tx_lon = cfg.get("tx_lon")
        # A transmitter on the equator or the prime meridian is a real tower.
        if tx_lat is not None and tx_lon is not None:
            key = f"{tx_lat:.4f},{tx_lon:.4f}"
            if key not in towers:
                towers[key] = {
                    "lat": tx_lat,
                    "lon": tx_lon,
                    "frequency": carrier_hz(cfg),
                    "nodes_using": [],
                }
            towers[key]["nodes_using"].append(nid)
    result_bytes = orjson.dumps({"_source": "live", "towers": towers, "total": len(towers)})
    _towers_config_cache = (now, result_bytes)
    return Response(content=result_bytes, media_type="application/json")


class ConfigUpdate(BaseModel):
    config: dict


@router.put("/config/nodes")
async def update_node_config(body: ConfigUpdate, _admin=Depends(require_admin)):
    global _nodes_config_cache
    _nodes_config_cache = None  # invalidate live cache
    fp = runtime_path("nodes_config.json")
    fp.parent.mkdir(parents=True, exist_ok=True)
    # Save version history
    _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    if fp.exists():
        history_fp = _CONFIG_DIR / f"nodes_{ts}.json"
        write_runtime_file(history_fp, fp.read_text(encoding="utf-8"))
    # Atomic because this is a runtime overlay in a persistent volume: a
    # truncated write outlives the request that made it, and the next boot
    # reads whatever is on disk.
    write_runtime_file(fp, json.dumps(body.config, indent=2))
    log_event("config", "Node config updated", "info")
    return {"status": "ok", "saved_at": ts}


@router.get("/config/history")
async def config_history(_admin=Depends(require_admin)):
    _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(_CONFIG_DIR.glob("*.json"), reverse=True)
    result = []
    for f in files[:50]:
        name = f.stem  # e.g. "nodes_1711234567"
        parts = name.rsplit("_", 1)
        config_type = parts[0] if len(parts) > 1 else name
        ts = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        result.append({"filename": f.name, "type": config_type, "timestamp": ts, "size": f.stat().st_size})
    return result


# ── Storage stats ─────────────────────────────────────────────────────────────
# Results are pre-computed by storage_refresh_task (services/tasks/storage_refresh.py)
# and stored in state.latest_storage_bytes. The endpoint just returns those bytes.

# TTL cache for live-generated node/tower config (active when JSON files absent)
_nodes_config_cache: tuple | None = None
_towers_config_cache: tuple | None = None
_CONFIG_LIVE_CACHE_TTL = CONFIG_LIVE_CACHE_TTL_S


@router.get("/storage")
async def storage_stats(_admin=Depends(require_admin)):
    if state.latest_storage_bytes == b"{}":
        # Background task hasn't completed its first scan yet (startup in progress).
        # Return 202 so the frontend knows to retry rather than treating it as an error.
        return Response(content=b'{"status":"initializing"}', status_code=202, media_type="application/json")
    return Response(content=state.latest_storage_bytes, media_type="application/json")


def _reset_for_tests() -> None:
    """Reset the leaderboard's in-flight state, which moved to routes/radar.py
    with GET /api/radar/leaderboard; tests/conftest.py still resets this module
    by name."""
    from routes import radar

    radar._reset_for_tests()


@router.get("/metrics")
async def system_metrics(_user=Depends(require_admin)):
    """Operational metrics: task health, error counts, queue depths."""
    import resource
    import shutil

    rusage = resource.getrusage(resource.RUSAGE_SELF)
    # ru_maxrss is in KB on Linux, bytes on macOS — normalise to MB
    import sys

    rss_mb = rusage.ru_maxrss / 1024 if sys.platform == "linux" else rusage.ru_maxrss / (1024 * 1024)

    disk = shutil.disk_usage(state.COVERAGE_STORAGE_DIR)

    return {
        "task_last_success": dict(state.task_last_success),
        # Snapshot under the same lock bump_task_error takes: a bare dict()
        # over a dict a worker thread is inserting into can raise
        # "dictionary changed size during iteration" on this request path.
        "task_error_counts": state.task_error_snapshot(),
        "frame_queue_depth": state.frame_queue.qsize(),
        "frame_queue_max": state.frame_queue.maxsize,
        "frames_dropped": state.frames_dropped,
        "frames_processed": state.frames_processed,
        "solver_successes": state.solver_successes,
        "solver_failures": state.solver_failures,
        # Which gate is eating the solves — a per-reason split of the
        # aggregate above, not a sibling of it.
        "solver_failures_by_reason": {
            "exception": state.solver_fail_exception,
            "unconverged": state.solver_fail_unconverged,
            "rms_delay": state.solver_fail_rms_delay,
            "rms_doppler": state.solver_fail_rms_doppler,
            "beam": state.solver_fail_beam,
            "displacement": state.solver_fail_displacement,
            # Dark-lane subset of "displacement" above, not a sibling: a dark
            # reject increments both, so the aggregate stays comparable while
            # this line shows how much of it is dark.
            "displacement_dark": state.solver_fail_displacement_dark,
        },
        "solver_pool_timeouts": state.solver_pool_timeouts,
        "solver_queue_depth": state.solver_queue.qsize(),
        "solver_queue_drops": state.solver_queue_drops,
        "solver_stale_drops": state.solver_stale_drops,
        "solver_resolve_skips": state.solver_resolve_skips,
        "tracks_stale_skipped": state.tracks_stale_skipped,
        "solver_epoch_align_skipped": state.solver_epoch_align_skipped,
        "mn_superseded": state.mn_superseded,
        "solver_trimmed": state.solver_trimmed,
        # Overlap grids rebuilt because a node's observed coverage tightened,
        # and how many nodes triggered it.  Zero against populated polygons
        # means the prior is not reaching the grids.
        "coverage_rebuilds": state.coverage_rebuilds,
        "coverage_rebuild_nodes": state.coverage_rebuild_nodes,
        # Nodes whose digest has moved but whose grids are still queued behind
        # the per-cycle rebuild budget.  A depth that never returns to zero
        # means the budget is below the fleet's trigger rate.
        "coverage_rebuild_backlog": state.coverage_rebuild_backlog,
        # How long the front of that queue has waited, as of the last cycle.
        # Read it with the backlog, not instead of it: a steady depth whose
        # front turns over is the budget working, a front that waits longer
        # every cycle is a budget too small.  Same judgement /api/health makes
        # (services/health.py), exposed so a soak can watch it directly.
        "coverage_rebuild_oldest_wait_s": round(state.coverage_rebuild_oldest_wait_s, 1),
        # Teleporting emits (mis-association noise).  Debug counter only —
        # jumps no longer mark tracks anomalous.
        "position_jump_events": state.position_jump_events,
        "solver_last_latency_s": round(state.solver_last_latency_s, 3),
        "solver_avg_latency_s": round(state.solver_total_latency_s / max(state.solver_total_solved, 1), 2),
        "solver_queue_pct": round(state.solver_queue.qsize() / max(state.solver_queue.maxsize, 1) * 100, 1),
        "connected_nodes": len([n for n in list(state.connected_nodes.values()) if n.get("status") == "active"]),
        "peak_connected_nodes": state.peak_connected_nodes,
        "active_geo_aircraft": len(state.active_geo_aircraft),
        "multinode_tracks": len(state.multinode_tracks),
        "adsb_aircraft": len(state.adsb_aircraft),
        # Store sizes that used to grow without bound — exposed so a soak can
        # watch them plateau instead of trusting the fix.
        "track_arc_motion": len(state.track_arc_motion),
        "track_last_emit": len(state.track_last_emit),
        "track_gate_hold": len(state.track_gate_hold),
        "mn_pos_history": multinode_identity.mn_pos_history_size(),
        "track_histories": len(state.track_histories),
        "ground_truth_trails": len(state.ground_truth_trails),
        "ws_clients": len(state.ws_clients),
        "ws_send_timeouts": state.ws_send_timeouts,
        "ws_live_clients": len(state.ws_live_clients),
        "stale_tasks": get_stale_tasks(),
        "process_rss_mb": round(rss_mb, 1),
        "load_avg": list(os.getloadavg()),
        "disk_total_gb": round(disk.total / (1024**3), 1),
        "disk_used_gb": round(disk.used / (1024**3), 1),
        "disk_free_gb": round(disk.free / (1024**3), 1),
    }


@router.post("/coverage/dump")
async def coverage_dump(_user=Depends(require_admin)):
    """Flush runtime coverage data to disk and generate an HTML report.

    Only meaningful when the server was started with ``COVERAGE_ENABLED=1``.
    Collection continues after the dump — no restart required.
    """
    import services.runtime_coverage as _rc

    html_dir = await asyncio.get_running_loop().run_in_executor(_admin_executor, _rc.save)
    if html_dir is None:
        return {"status": "disabled", "detail": "COVERAGE_ENABLED is not set"}
    return {"status": "ok", "html_report": html_dir}
