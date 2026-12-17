"""POST /api/internal/fleet/mender: a sender outside the server posts what
Mender knows about each device, a batch at a time.

For the admin console's fleet pages only (core/fleet_mender.py). It is not the
Mender mirror's snapshot route (routes/mender_sync.py) and shares nothing with
it: not the token, not the tables. Registration never reads what arrives here.

The route does not exist until FLEET_MENDER_TOKEN is set: every request
answers 404, as an unknown path does. The same batch can be posted by an
administrator at POST /api/admin/fleet-mender.
"""

import hmac
import json
import logging
import os
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from core.users import get_async_session
from services import fleet_mender

logger = logging.getLogger(__name__)

router = APIRouter()

BATCH_PATH = "/api/internal/fleet/mender"
# nginx refuses a body over 1 MiB before it reaches here (client_max_body_size
# is left at its default for this path), so a larger cap would promise what
# the deployment does not deliver. A sender with more sends more batches.
MAX_BODY_BYTES = 1024 * 1024
MIN_TOKEN_CHARS = 32


def _now() -> datetime:
    return datetime.now(UTC)


def _configured_token() -> bytes | None:
    """FLEET_MENDER_TOKEN as bytes, or None while the route should not exist."""
    token = (os.getenv("FLEET_MENDER_TOKEN") or "").strip()
    return token.encode() if len(token) >= MIN_TOKEN_CHARS else None


def _presented_token(request: Request) -> bytes | None:
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        return None
    scheme, _, credentials = values[0].partition(" ")
    if scheme.lower() != "bearer":
        return None
    # Starlette decodes header values as latin-1, so this gives back the bytes
    # on the wire; compare_digest refuses a str holding non-ASCII.
    return credentials.strip(" ").encode("latin-1")


async def _read_capped(request: Request) -> bytes | None:
    """The body, or None as soon as it is known to exceed MAX_BODY_BYTES."""
    try:
        declared = int(request.headers.get("content-length", ""))
    except ValueError:
        declared = None
    if declared is not None and declared > MAX_BODY_BYTES:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(BATCH_PATH)
async def receive_batch(request: Request, session: AsyncSession = Depends(get_async_session)) -> JSONResponse:
    expected = _configured_token()
    if expected is None:
        raise HTTPException(status_code=404)
    presented = _presented_token(request)
    if presented is None or not hmac.compare_digest(presented, expected):
        return JSONResponse({"detail": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})

    body = await _read_capped(request)
    if body is None:
        return JSONResponse({"detail": f"Request body too large (max {MAX_BODY_BYTES} bytes)"}, status_code=413)
    try:
        result = await fleet_mender.store(session, json.loads(body), _now())
    except ValueError as error:
        # json.JSONDecodeError is one: a body that is not JSON is not a batch.
        await session.rollback()
        return JSONResponse({"detail": str(error)}, status_code=422)
    await session.commit()
    logger.info(
        "fleet mender batch applied: %d stored, %d unchanged, %d rejected",
        result["stored"],
        result["unchanged"],
        len(result["rejected"]),
    )
    return JSONResponse(result)
