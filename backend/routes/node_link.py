"""`/v1/nodes/link`, where a computer asks to be linked to its owner and, once
they have approved, registers as a desktop node.

The router carries no prefix of the node API's: `routes/nodes.py` supplies it at
mount. Unauthenticated, as registration is: the computer has no credential until
this gives it one.

Absent (404) wherever DESKTOP_LINKING_ENABLED is not exactly `1`, as though
unmounted. A desktop already registered does not come through here, so its data
goes on. The owner's side of it is routes/link.py.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from core.node_links import PENDING_S, POLL_INTERVAL_S
from core.users import get_async_session
from routes.node_responses import (
    INVALID_LINK_BODY,
    INVALID_LINK_REGISTRATION,
    LINK_NOT_FOUND,
    LINK_RATE_LIMITED,
    LINK_REFUSED,
    LINK_UNAVAILABLE,
    NODE_BODY_LIMITS,
    SERVER_ERROR,
    TOO_LARGE,
)
from routes.node_schemas import (
    ErrorBody,
    LinkPollRequest,
    LinkPollResponse,
    LinkRegisterRequest,
    LinkRegisterResponse,
    LinkStartRequest,
    LinkStartResponse,
)
from services import desktops, node_linking
from services.client_source import client_source
from services.node_linking import LinkRefused


def _open() -> None:
    if not desktops.linking_enabled():
        raise HTTPException(404, "not_found")


# A router dependency runs before the body is validated, so a closed switch
# answers 404 whatever was sent.
router = APIRouter(prefix="/link", tags=["registration"], dependencies=[Depends(_open)])

_REFUSALS: dict[int | str, dict[str, Any]] = {
    404: LINK_NOT_FOUND,
    413: TOO_LARGE,
    429: LINK_RATE_LIMITED,
    503: LINK_UNAVAILABLE,
    "5XX": SERVER_ERROR,
}


def _refused(refusal: LinkRefused) -> JSONResponse:
    """The contract's `Error`, with a Retry-After where waiting helps."""
    body = ErrorBody(error=refusal.error, detail=refusal.detail).model_dump()
    headers = None if refusal.retry_after_s is None else {"Retry-After": str(refusal.retry_after_s)}
    return JSONResponse(body, status_code=refusal.status_code, headers=headers)


_START_DESCRIPTION = f"""\
Unauthenticated. How a program on its owner's own computer, a desktop node, becomes a node:

1. it asks for a code here, when somebody at the computer wants it linked;
2. it shows `user_code` and `verification_uri`, and polls `POST /v1/nodes/link/poll`;
3. the owner opens the address, signs in, compares the code and confirms;
4. it registers with `POST /v1/nodes/link/register`, and is a node like any other.

This is the device flow of RFC 8628, with the names that document gives the fields.

`machine_id` says which computer is asking: the SHA-256 of an id the operating system gives the
computer, as 64 lowercase hex digits, so the id itself never leaves it. It has to come out the
same every time and different on every computer. It lets the owner be asked whether this is a
computer they had before, and it is sent with every later call: here, when registering, and
beside the token as `Retina-Machine-Id`.

`device_code` is a secret. Whoever has it can register as the node its owner approved, so keep
it in a file nobody else can read, send it nowhere but to the two calls below, and never show or
log it. `user_code` is the one to show, large and exactly as given, and
`verification_uri_complete` is the address with the code in it, for a link or a QR code. Show
the code beside such a link all the same: comparing it is how the owner knows the request is
their own.

The code waits {PENDING_S // 60} minutes for an answer. Nothing else has happened by then: no node exists, and an
old node the owner means to replace keeps running until this computer has registered.
"""

_POLL_DESCRIPTION = f"""\
Unauthenticated. Whether the owner has answered.

Wait `interval` seconds between two polls, {POLL_INTERVAL_S} to begin with, and always the number in the last
answer. After no answer at all, or a `5XX`, wait longer each time.

| `status` | What to do |
|---|---|
| `pending` | Nobody has answered yet. Keep polling |
| `slow_down` | The same, but this poll came too soon and `interval` has gone up. Keep to the new one from now on |
| `approved` | Register with `POST /v1/nodes/link/register`. There are 24 hours for it, so somebody can finish setting the node up first, and nothing to poll for meanwhile |
| `denied` | The owner refused. Forget the code, and ask for another only when somebody at the computer wants to |
| `expired` | The code is no longer good: nobody answered in time, it has been used, or the server does not know it. As with `denied` |
"""

_REGISTER_DESCRIPTION = """\
Unauthenticated, but for the code. Turns an approval into a node with a token of its own.

Call it once `POST /v1/nodes/link/poll` says `approved` and the node has a configuration to send.
`device_code` and `machine_id` are the ones of the request that was approved: a code is good on
its own computer only. `config` is the same object as on `POST /v1/nodes/register`, and the
agreements are the same but for remote management, which a desktop does not have.

The answer carries `node_id`, which the server chooses. It can be the id of a node the owner had
before, when they said that this is the same computer or replaces one, and that node's earlier
token is dead from then on. Store the token as any node does, readable by nobody else, and send
it with `Retina-Machine-Id`. From here on a desktop is a node like any other: heartbeats,
configuration and detections.

## If the answer is lost

Register again with the same code. Until the token it gave has been used, the answer is the same
node with a new token, and the token before it is dead. So store the token before the first
call that uses it. Once it has been used, the code is spent.

## What a refusal means

A `400` or a `503` leaves the approval good, and so does `desktop_limit`: put right what it names,
and register again with the same code. `link_invalid` is the end of the code.

## When the token stops working

A `401` later on means the owner unlinked this computer, or another one took its node over. Stop
sending, say so, and ask for a new code only when somebody at the computer wants to link it again.
Never do it automatically: the owner has to confirm every code.
"""


@router.post(
    "",
    response_model=LinkStartResponse,
    responses={400: INVALID_LINK_BODY, **_REFUSALS},
    summary="Ask for a code to link this computer with.",
    description=_START_DESCRIPTION,
    response_description="Show `user_code`, keep `device_code` secret, and start polling.",
    operation_id="startNodeLink",
    openapi_extra={
        "x-cadence": "when somebody at the computer asks for it, and never automatically",
        "x-max-body-bytes": NODE_BODY_LIMITS["/v1/nodes/link"],
    },
)
async def start_node_link(
    asked: LinkStartRequest,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> LinkStartResponse | JSONResponse:
    try:
        started = await node_linking.start(
            session,
            source=client_source(request),
            machine_id=asked.machine_id,
            device_type=asked.device_type,
            app_version=asked.app_version,
        )
    except LinkRefused as refusal:
        return _refused(refusal)
    return LinkStartResponse(
        device_code=started.device_code,
        user_code=started.user_code,
        verification_uri=started.page,
        verification_uri_complete=started.page_with_code,
        expires_in=PENDING_S,
        interval=POLL_INTERVAL_S,
    )


@router.post(
    "/poll",
    response_model=LinkPollResponse,
    responses={400: INVALID_LINK_BODY, **_REFUSALS},
    summary="Ask whether the owner has answered.",
    description=_POLL_DESCRIPTION,
    response_description="Where the request stands, and how long to wait before the next poll.",
    operation_id="pollNodeLink",
    openapi_extra={
        "x-cadence": "every `interval` seconds while a code waits for its answer",
        "x-max-body-bytes": NODE_BODY_LIMITS["/v1/nodes/link/poll"],
    },
)
async def poll_node_link(
    asked: LinkPollRequest,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> LinkPollResponse | JSONResponse:
    try:
        standing = await node_linking.poll(session, source=client_source(request), device_code=asked.device_code)
    except LinkRefused as refusal:
        return _refused(refusal)
    return LinkPollResponse(status=standing.status, interval=standing.interval)


@router.post(
    "/register",
    response_model=LinkRegisterResponse,
    responses={400: INVALID_LINK_REGISTRATION, 403: LINK_REFUSED, **_REFUSALS},
    summary="Register an approved computer and obtain its bearer token.",
    description=_REGISTER_DESCRIPTION,
    response_description="Registered. Store `node_id` and the token together, then move on to heartbeat and detections.",
    operation_id="registerLinkedNode",
    openapi_extra={
        "x-cadence": "once per approved code, and again only while the answer is missing",
        "x-max-body-bytes": NODE_BODY_LIMITS["/v1/nodes/link/register"],
    },
)
async def register_linked_node(
    asked: LinkRegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> LinkRegisterResponse | JSONResponse:
    try:
        registered = await node_linking.register(
            session,
            source=client_source(request),
            device_code=asked.device_code,
            machine_id=asked.machine_id,
            board_model=asked.board_model,
            agreements=asked.agreements,
            config=asked.config,
        )
    except LinkRefused as refusal:
        return _refused(refusal)
    return LinkRegisterResponse(
        node_id=registered.node_id,
        token=registered.token,
        node_ref=registered.node_ref,
        config_version=registered.config_version,
        server_time=datetime.now(UTC),
    )
