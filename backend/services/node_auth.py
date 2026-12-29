"""Node bearer tokens and the public identifier.

Only the SHA-256 of a bearer is stored: a per-row salted hash could carry neither
a unique index nor a lookup. There is no cache, so revocation takes effect on the
next request rather than needing an invalidation path, and the service is not
pinned to a single uvicorn worker. Twelve nodes at 2 Hz is 24 indexed reads a
second against WAL-mode SQLite, which the read budget absorbs.

Minting and revoking do not commit. Registration writes a node, an agreement
set, a config version, a revocation and a token; the route owns that transaction
so a failure part-way through cannot leave a node with its old token revoked and
no new one.

A desktop's token is good on one computer only, the one that says it is the
machine the node was linked on, because its files are easily copied to another.
The first use of one is written down, which is what ends the time its computer
may ask for it again (services/node_linking.py).
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from fastapi.security import HTTPBearer
from pydantic import WithJsonSchema
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from core.node_ids import DESKTOP, system_of
from core.nodes import Desktop, NodeToken
from core.users import get_async_session

_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"

# Declared purely so the generated contract carries `bearerAuth`. Without it the
# schema describes the endpoints with no credential at all, and a client
# generated from the published file would not send the header the server
# requires. The routers that authenticate depend on this; `bearer_node` below
# still reads the header itself.
#
# `auto_error=False` because the refusal is not the framework's to make: its own
# is a 403 in FastAPI's shape, where the contract wants a 401 in the node error
# taxonomy, and it would fire ahead of `bearer_node` and hide it.
node_bearer_scheme = HTTPBearer(
    scheme_name="bearerAuth",
    auto_error=False,
    description=(
        "The token minted by `POST /v1/nodes/register` or `POST /v1/nodes/link/register`, persisted "
        "at mode 0600 under `/data`. "
        "Sent as `Authorization: Bearer <token>`. There is no expiry: a token dies by being "
        "revoked and by nothing else."
    ),
)

# A parameter of `bearer_node`, so every operation that takes a bearer publishes
# it. The pattern is published and not enforced: whatever is not the machine on
# record is one refusal.
_MachineId = Annotated[
    str | None,
    WithJsonSchema({"type": "string", "pattern": "^[0-9a-f]{64}$"}),
    Header(
        alias="Retina-Machine-Id",
        description="Required of a desktop, a node whose id starts with `dsk`: the `machine_id` it "
        "was linked with, worked out again at every start rather than kept beside the token. Any "
        "other node leaves it out, and it is ignored there.",
    ),
]


def mint_node_ref() -> str:
    """Fifteen characters, roughly 62 bits after the prefix."""
    return "nde" + "".join(secrets.choice(_ALPHABET) for _ in range(12))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def mint_token(session: AsyncSession, node_id: str) -> str:
    """Mint a bearer and flush it. The caller commits."""
    token = secrets.token_urlsafe(32)
    session.add(NodeToken(node_id=node_id, token_hash=token_hash(token)))
    await session.flush()
    return token


async def revoke_tokens(session: AsyncSession, node_id: str, *, reason: str) -> int:
    """Revoke every live token for a node and flush. The caller commits."""
    rows = (
        (await session.execute(select(NodeToken).where(NodeToken.node_id == node_id, NodeToken.revoked_at.is_(None))))
        .scalars()
        .all()
    )
    now = datetime.now(UTC)
    for row in rows:
        row.revoked_at = now
        row.revoked_reason = reason
    await session.flush()
    return len(rows)


async def revoke_live_token(session: AsyncSession, hashed: str, *, reason: str) -> bool:
    """Revoke the one token with this hash, and answer whether it was live until
    now. In a single write, so of two callers at once one is told so. The caller
    commits."""
    ended = await session.scalar(
        update(NodeToken)
        .where(NodeToken.token_hash == hashed, NodeToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC), revoked_reason=reason)
        .returning(NodeToken.id)
    )
    return ended is not None


async def bearer_node(
    request: Request,
    session: AsyncSession = Depends(get_async_session),
    machine_id: _MachineId = None,
) -> str:
    """Resolve the Authorization header to a node_id, or raise 401.

    The only authentication predicate is a live row: there is no expiry, so a
    token dies by being revoked and by nothing else. A desktop's has to come
    from its own computer besides, or it is a 403, and its hash is left on
    `request.state.desktop_token`.
    """
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    # RFC 7235 makes auth-scheme case-insensitive, so `bearer` is as good as
    # `Bearer`. Our own nodes send the capitalised form the spec writes, but a
    # conformant client sending the other one is not an authentication failure.
    if scheme.lower() != "bearer" or not presented.strip():
        raise HTTPException(status_code=401, detail="unauthorized")
    row = (
        await session.execute(
            select(NodeToken).where(
                NodeToken.token_hash == token_hash(presented.strip()),
                NodeToken.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    node_id = row.node_id
    if system_of(node_id) == DESKTOP:
        # Before the calls below: a rollback in them expires `row`.
        request.state.desktop_token = row.token_hash
        await _check_machine(session, node_id, machine_id)
        if row.last_used_at is None:
            await _record_first_use(session, row.id)
    return node_id


async def _check_machine(session: AsyncSession, node_id: str, machine_id: str | None) -> None:
    """Refuse a desktop's token on any computer but the one the node was linked on.

    A 403 and nothing else: the token stays good, so a copy of the node's files
    cannot stop the original.
    """
    linked_on = await session.scalar(select(Desktop.machine_hash).where(Desktop.node_id == node_id))
    # As bytes, since a header can hold what compare_digest refuses in a string.
    if not linked_on or not hmac.compare_digest(linked_on.encode(), (machine_id or "").encode()):
        raise HTTPException(status_code=403, detail="wrong_machine")


async def _record_first_use(session: AsyncSession, token_id: int) -> None:
    """Write down that the token has been used, in a transaction of its own that
    is over before the request goes on.

    A 401 when it was revoked after it was read: its computer registered again,
    and the token that got is the one that counts. While somebody else holds the
    database's lock the next request writes it down instead.
    """
    try:
        live = await session.scalar(
            update(NodeToken)
            .where(NodeToken.id == token_id, NodeToken.last_used_at.is_(None), NodeToken.revoked_at.is_(None))
            .values(last_used_at=datetime.now(UTC))
            .returning(NodeToken.id)
        )
        if live is None:
            # Another request was first, or the token is dead by now.
            live = await session.scalar(
                select(NodeToken.id).where(NodeToken.id == token_id, NodeToken.revoked_at.is_(None))
            )
        await session.commit()
    except OperationalError as exc:
        await session.rollback()
        if "database is locked" not in str(exc.orig):
            raise
        return
    if live is None:
        raise HTTPException(status_code=401, detail="unauthorized")
