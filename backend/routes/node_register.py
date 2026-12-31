"""POST /v1/nodes/register, the one-off handshake that mints a node's token.

The router carries no prefix: `routes/nodes.py` supplies it at mount. The
handler lands here and answers 200 on success.

Two orderings in the handler are requirements rather than preferences, and each
is wrong in an obvious-looking alternative:

The rate limiter runs before the Mender call (D26), so an unauthenticated caller
cannot drive traffic at the Mender tenant by looping on registration.

Configuration validation runs after identity resolution. A 400 reachable ahead
of it would turn the difference between 400 and 403 into an oracle for which
node identities exist, which is the whole reason every refusal here shares one
body. `RegisterRequest.config` is untyped for the same reason: a Pydantic model
would 422 ahead of the handler and reintroduce the oracle from the framework
side. A signature is checked between the two (services/registration_proof.py): one
that does not verify is refused like an identity that did not resolve, whatever
the configuration says.

The endpoint is unauthenticated. A node_id that is new registers once Mender
has accepted it. One that is registered already registers again only with an
approval from its verified owner or an administrator, or when it has no
verified owner and nothing has been heard from it for REREGISTER_QUIET_S
(services/reregistration.py). Any other attempt is held: it answers the 403
every refusal shares, nothing about the node changes, and a verified owner is
mailed a link to the node's page, at most once every 6 hours.

A node signs its registration with its device key, and the key is stored with
the registration. From then on, and for every node while
NODE_REGISTER_PROOF_REQUIRED is on, a registration without a signature is
refused before its configuration is looked at, and one for a registered node is
held without a mail. An approval given while a signed attempt is held admits only
the key that signed it, and an unsigned attempt takes that one's place only once
Mender accepts another key for the node.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.openapi.models import ParameterInType
from fastapi.responses import JSONResponse
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from core.nodes import Node
from core.users import get_async_session
from routes.node_responses import (
    INVALID_REGISTRATION,
    NODE_BODY_LIMITS,
    REGISTRATION_REFUSED,
    SERVER_ERROR,
    TOO_LARGE,
)
from routes.node_schemas import Agreements, ErrorBody, RegisterRequest, RegisterResponse
from services import mail_outbox, publication, registration_proof, reregistration
from services.client_source import client_source
from services.mender import MenderUnreachable, lookup_device
from services.node_auth import mint_node_ref, mint_token, revoke_tokens
from services.node_config import ConfigInvalid, validate_config
from services.node_config_store import upsert_config
from services.node_contact_store import delete_contact
from services.node_pipeline import register_with_pipeline
from services.node_rate_limits import Refusal, registration_limiter
from services.node_refusals import REFUSAL_BODY, refusal_retry_after

logger = logging.getLogger(__name__)

# No security dependency, so the generated operation carries no `security` and
# says for itself that it is unauthenticated. Tag as in the sibling modules.
router = APIRouter(tags=["registration"])

# The contract's bound on Error.detail, which ErrorBody enforces.
ERROR_DETAIL_MAX = 512


def _render(refusal: Refusal) -> JSONResponse:
    """One place builds a refusal response, so no caller can vary the shape.

    The limiter hands back its refusal as data, already carrying the shared body
    and a Retry-After drawn from the same jittered range as every other class.
    """
    return JSONResponse(
        refusal.body,
        status_code=refusal.status_code,
        headers={"Retry-After": str(refusal.retry_after_s)},
    )


def _refuse() -> JSONResponse:
    """Unknown device, not yet accepted, Mender unreachable, and a signature
    that does not verify or is missing where one is needed, identically."""
    return _render(Refusal(403, dict(REFUSAL_BODY), refusal_retry_after()))


def _apply_agreements(node: Node, agreements: Agreements) -> None:
    """The record of what the owner accepted, written out rather than implied.

    Rewritten on every registration, not only the first: the three records are
    separately versioned because they are withdrawn separately, and a board that
    comes back having withdrawn one must not be left carrying the old one.

    The publication record is the exception once an owner has chosen on the
    website, which leaves a date and no version (services/owner_nodes.py,
    _write_publication): that choice stands, and what the node sends is not
    applied. A change of owner ends it when it was `public`
    (services/node_claim_store.py, _end_public_choice).
    """
    node.licence_version = agreements.licence.version
    node.licence_accepted_at = agreements.licence.accepted_at
    node.remote_management_version = agreements.remote_management.version
    node.remote_management_accepted_at = agreements.remote_management.accepted_at
    if node.publication_chosen_at is None or node.publication_version is not None:
        node.publication = agreements.publication.choice
        node.publication_version = agreements.publication.version
        node.publication_chosen_at = agreements.publication.accepted_at


# The published description, written for whoever implements a node against this
# document. Given explicitly rather than left to the handler's docstring, which
# FastAPI would otherwise publish: that docstring is for whoever changes this
# module and talks about oracles and transaction boundaries, which is the wrong
# half of the story for a client and not one this end should be broadcasting.
_DESCRIPTION = """\
Unauthenticated. Called once, when the node has a `node_id` but no token.

## Preconditions

The node must be enrolled with and accepted by Mender before it registers. The server asks
Mender directly, while the request is open, so a node registering in the gap between
enrolling and being accepted is refused and must retry.

## Signing the registration

A node signs every registration it sends with its device key, the private key whose public
half it enrolled with. The signature is over four lines of ASCII, joined by single line feeds
with none after the last:

1. `retina-node-registration-v1`
2. the `node_id`, as in the body
3. the `Retina-Node-Timestamp` header, exactly as sent
4. the SHA-256 of the body, as 64 lowercase hex digits

The hash is over the exact bytes sent, so serialise the body once, then hash and send those
bytes. For the node `ret0a1b2c3d` at Unix time 1790000000, with a body cut down for this
example to the 25 bytes `{"node_id":"ret0a1b2c3d"}`, the text to sign is

```
retina-node-registration-v1
ret0a1b2c3d
1790000000
aaae71823b9e8b4306e7a3a0c5a9386838064e0a439dce3832eb69d490761add
```

and the request carries both headers, the signature being a placeholder here:

```
Retina-Node-Timestamp: 1790000000
Retina-Node-Signature: v1=c2hvcnRlbmVkIGZvciB0aGUgZXhhbXBsZQ==
```

The timestamp is Unix time in whole seconds, 1 to 12 digits. The signature header is `v1=`
followed by the signature in standard base64 with padding. The key's type says how to sign:

| Key | Signature |
|---|---|
| Ed25519 | Ed25519 over the text itself, not prehashed |
| ECDSA P-256 | ECDSA with SHA-256, DER-encoded |
| RSA, 2048 to 4096 bits | PKCS#1 v1.5 with SHA-256 |

The type is not named on the wire: the server takes it from the key it holds for the node.
A key of any other type or size is not usable.

Send both headers or neither. When either is there, anything other than one well-formed value
of each with a signature that verifies is refused, with the same `403` as every failure below.

The timestamp has to be within 10 minutes of the server's clock, by default. Use the server's
time rather than the board's, which may not be set yet: the `Date` header of its last answer
plus the time since. Before any answer there is only the board's clock. If that is wrong the
first attempt is refused, and the `Date` on the refusal gets the next one in. Sign each
attempt anew.

A node without a usable key registers without the headers. A server may be set to require
them, and once a node has registered with a signature it always needs one.

## Failure handling

Registration failures are deliberately opaque: unknown device, device not yet accepted by
Mender, a signature that does not verify or is missing where one is needed, a registered node
not yet allowed to register again, and an identity in cooldown all answer the same `403`, at
the same latency, with the same `Retry-After`. Rate limiting answers it too. Each response
carries `x-retry`, which is the field to act on.

Registration is limited per `node_id` at 5 an hour and 20 a day, and per network at 500
different nodes a day. An ordinary node uses a handful of attempts in its lifetime. One
waiting to be allowed to register again can use them all, and gets them back when it is
allowed. The backoff is worth making real and jittered: a CGNAT pool rebooting together is a
case the server is sized for, but a hot loop is not.

## Recovering a node that has lost its token

A reflashed board comes back with the same `node_id`, a new Mender keypair and no token. A
`node_id` that is already registered registers again only once its owner has allowed it on
the node's page in the dashboard, or an administrator has, or, for a node with no verified
owner, once nothing has been heard from it for a while. Until then it gets the same `403`,
and its verified owner, if it has one, is told by mail that it tried, at most once every
6 hours. An approval given after a signed attempt admits only the key that signed it, and a
signature does not replace the approval. Registering again revokes the previous token.
There is nothing to build for it, but it is worth knowing when a reflashed board sits in a
retry loop and the logs say nothing useful: it is waiting for that approval.
"""


# Declared here rather than as handler parameters, so FastAPI publishes them and
# never validates them: every fault in them is the shared 403, not a 400. `in` is
# the enum member because FastAPI, given the plain string, publishes the whole
# operation in another key order than its siblings.
_SIGNATURE_PARAMETERS: list[dict[str, Any]] = [
    {
        "name": registration_proof.TIMESTAMP_HEADER,
        "in": ParameterInType.header,
        "required": False,
        "description": "When the registration was signed, as Unix time in whole seconds. Sent with "
        "`Retina-Node-Signature` or not at all.",
        "schema": {"type": "string", "pattern": "^[0-9]{1,12}$", "maxLength": 12},
        "example": "1790000000",
    },
    {
        "name": registration_proof.SIGNATURE_HEADER,
        "in": ParameterInType.header,
        "required": False,
        "description": "`v1=` and the signature by the node's device key, in standard base64 with "
        "padding. The operation's description says what is signed and how.",
        "schema": {"type": "string", "pattern": "^v1=[A-Za-z0-9+/]+={0,2}$", "maxLength": 1024},
        "example": "v1=c2hvcnRlbmVkIGZvciB0aGUgZXhhbXBsZQ==",
    },
]


# response_model rather than inference from the return annotation: FastAPI
# cannot build a response field from a union with a Response in it, and the
# refusals are rendered as JSONResponse so they carry a Retry-After header.
#
# No 429 is published, and that is not an omission. The contract used to declare
# one, but registration is limited per node_id and answers the shared 403 when it
# refuses, precisely so the status cannot confirm to an unauthenticated caller
# that the identity it named is one the server is tracking. A generated contract
# says what the server does, so a 429 no code path can reach does not appear.
@router.post(
    "/register",
    response_model=RegisterResponse,
    responses={
        400: INVALID_REGISTRATION,
        403: REGISTRATION_REFUSED,
        413: TOO_LARGE,
        "5XX": SERVER_ERROR,
    },
    summary="Register a node and obtain its bearer token.",
    description=_DESCRIPTION,
    response_description="Registered. Store the token, cache `node_ref`, and move on to heartbeat and detections.",
    operation_id="registerNode",
    openapi_extra={
        "parameters": _SIGNATURE_PARAMETERS,
        "x-cadence": "once per node lifetime, plus operator reactivation",
        "x-max-body-bytes": NODE_BODY_LIMITS["/v1/nodes/register"],
    },
)
async def register_node(
    request: RegisterRequest,
    http_request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> RegisterResponse | JSONResponse:
    # Resolved at call time rather than bound at import, so a test's patch of
    # services.alerting.send_alert is the function this calls. Same reason
    # services/node_pipeline.py imports it inside the function body.
    from services.alerting import send_alert

    # D26: before the Mender call, and keyed on the node_id in the body, which is
    # the only identity an unauthenticated caller offers. Its address only says whose
    # share of the node_ids a new one is counted against. The model has already held
    # it to `^ret[0-9a-f]{8}$`, which is also what keeps an empty one away
    # from lookup_device: that matches on `identity_data["node_id"]`, and Mender
    # records carrying no node_id read as the empty string, so `lookup_device("")`
    # would resolve to the first of them rather than to nothing.
    #
    # Every admitted attempt is counted, including one that turns out to name an
    # identity Mender does not know or has not accepted. The contract says the
    # counters exclude attempts that could never have succeeded, which cannot be
    # done from ahead of the lookup: crediting an attempt back once Mender has
    # answered is the same as not limiting the lookup at all, which is what D26
    # asks for. A node waiting on Mender acceptance therefore spends its
    # allowance while it waits. See 86cb5dcra.
    refusal = registration_limiter.admit(request.node_id, client_source(http_request))
    if refusal is not None:
        return _render(refusal)

    # The session is for MENDER_SOURCE=mirror and shadow, which read the mirror
    # tables through it; the limiter above stays ahead of that read as well.
    try:
        device = await lookup_device(request.node_id, session)
    except MenderUnreachable as exc:
        # The one alert that distinguishes "could not ask" from "does not know".
        # Both are this same 403 on the wire, but only one of them means every
        # enrolment in the fleet is blocked. Nothing has been written yet, so
        # nothing is pending that this could alert ahead of. The reason is what
        # tells an operator a stale mirror from Mender being down.
        send_alert("mender_unreachable", f"registration for {request.node_id} could not reach Mender: {exc}")
        return _refuse()
    # A mirror entry the last snapshot could not store cleanly arrives as
    # "ambiguous": refused here like any device not accepted, without the
    # alert, since it blocks this node and not the fleet.
    if device is None or device.auth_status != "accepted":
        return _refuse()

    # Over the bytes as received: the model serialised again need not be them.
    try:
        proved = registration_proof.verify(
            http_request.headers,
            await http_request.body(),
            request.node_id,
            device.auth_set_pubkey,
            datetime.now(UTC),
        )
    except registration_proof.ProofRejected as exc:
        logger.warning("registration of %s refused: %s", request.node_id, exc)
        return _refuse()
    # The one key a signature could prove now, whether or not this request did.
    accepted = registration_proof.fingerprint(device.auth_set_pubkey)

    # Ahead of the configuration, so an unsigned caller gets no 400 either.
    if proved is None and await reregistration.needs_proof(session, request.node_id):
        logger.warning("registration of %s refused: not signed, and a signature is required", request.node_id)
        try:
            node = await session.get(Node, request.node_id)
            if node is not None:
                await _hold(session, node, datetime.now(UTC), None, accepted)
        except OperationalError as exc:
            return await _refuse_if_locked(session, exc)
        if node is not None:
            send_alert("registration_held", f"{request.node_id} asked to register again without proving its key; held")
        return _refuse()

    # Identity has resolved, so a 400 is now safe to return.
    try:
        config = validate_config(request.config)
    except ConfigInvalid as exc:
        # `detail` is the field name rather than a sentence: retina-gui puts it
        # next to the input it belongs to and owns the wording there. Built
        # through ErrorBody rather than as a literal so the contract's `Error`
        # shape and its bounds are enforced here as they are everywhere else.
        #
        # Truncated to that bound rather than trusted to fit. An unknown key is
        # named back to the caller, and a key is caller-supplied JSON: 513
        # characters of it inside the 8 KiB body cap would otherwise fail
        # ErrorBody's own validation and turn a 400 into a 500.
        detail = exc.field[:ERROR_DETAIL_MAX]
        return JSONResponse(ErrorBody(error="invalid_config", detail=detail).model_dump(), status_code=400)

    # One transaction from here. Every write below flushes and none of them
    # commits, so a failure part-way cannot leave a node whose previous token is
    # revoked and whose new one was never written.
    try:
        written = await _write_registration(session, request, config, proved, accepted)
    except IntegrityError:
        # Two registrations for one node_id can interleave: the Mender lookup
        # above is an await on a network call, so both can read no row, and the
        # loser's flush then hits the nodes primary key or the unique constraint
        # on (node_id, version). Refused with the shared body rather than left to
        # become a 500, since the node's own retry finds the row the winner
        # committed and takes the re-registration path.
        #
        # Any integrity violation is read as a lost race rather than only those
        # two constraints, which is safe because the transaction's writes are
        # known: five rows, plus on a registered node the delete of its contact
        # row, which has no dependents, the updates that close its approvals
        # and clear its held attempts, and the upsert of a held attempt and the
        # owner's mail, none of which can violate a constraint. A write added
        # here that could would want this revisited: it would be turned into a
        # routine refusal rather than surfacing.
        await session.rollback()
        return _refuse()
    except OperationalError as exc:
        return await _refuse_if_locked(session, exc)

    # Everything that is not a database write happens after the commit, so a
    # rolled back registration neither alerts about a revocation that did not
    # happen nor leaves the pipeline holding a node the database does not.
    if written is None:
        send_alert(
            "registration_held",
            f"{request.node_id} asked to register again; held until its owner or an administrator allows it",
        )
        # The refusal every other class answers with: only the published 403
        # description says a registered node can be held.
        return _refuse()
    node, way, version, token = written
    if way is not None:
        send_alert("registration_held", f"{request.node_id} re-registered ({way}); previous token revoked")
    # Active nodes only, matching prime_pipeline: the pipeline entry is what puts
    # a node on the map, and its status says whether the node is live, never what
    # the row says, so handing it a blocked board would undo the block everywhere
    # except the one place that reads node.status.
    if node.status == "active":
        await register_with_pipeline(session, node)
    return RegisterResponse(
        token=token,
        node_ref=node.node_ref,
        config_version=version,
        server_time=datetime.now(UTC),
    )


async def _refuse_if_locked(session: AsyncSession, exc: OperationalError) -> JSONResponse:
    """The shared refusal when `exc` is SQLite refusing the write lock, and
    `exc` raised again otherwise.

    Past the busy timeout, or a read in this transaction gone stale under
    another writer's commit, which no wait can fix. Nothing was written, and the
    node's retry decides again.
    """
    if "database is locked" not in str(exc.orig):
        raise exc
    await session.rollback()
    return _refuse()


async def _hold(session: AsyncSession, node: Node, now: datetime, proved: str | None, accepted: str | None) -> None:
    """Record a registered node's held attempt, and commit: the one write of a
    request that registers nothing."""
    mailed = await reregistration.hold(session, node, now, proved, accepted)
    await session.commit()
    if mailed:
        mail_outbox.wake()


async def _write_registration(
    session: AsyncSession,
    request: RegisterRequest,
    config: dict[str, Any],
    proved: str | None,
    accepted: str | None,
) -> tuple[Node, str | None, int, str] | None:
    """The node, its agreements, its configuration version and its token, once.

    `proved` is the fingerprint of the key that signed the request, None for an
    unsigned one, and `accepted` that of the key Mender accepts for the node,
    None when no signature could verify with it.

    Returns the node, how a registered node came to register again (None for a
    new one), the version the node now holds and its new bearer; or None when a
    registered node may not register again yet, and its attempt was held.
    Committing between any two of these would let a crash leave a board whose
    previous token is dead and whose new one was never written, so the commit is
    here and there is exactly one.
    """
    now = datetime.now(UTC)
    node = await session.get(Node, request.node_id)
    way = None
    if node is None:
        node = Node(node_id=request.node_id, node_ref=mint_node_ref(), board_model=request.board_model)
        session.add(node)
        # Flushed before upsert_config: node_configs.node_id is a foreign key and
        # SQLite has PRAGMA foreign_keys=ON (core/users.py).
        await session.flush()
    else:
        # Decided after every await on Mender, and claimed by a conditional
        # write that restates the decision, so a registration or heartbeat
        # committed since the reads is seen by the write itself.
        way = await reregistration.admit(session, request.node_id, now, proved)
        if way is None:
            # Nothing of the node's is written: not its token, agreements,
            # contact, configuration or last_seen_at, which a held retry loop
            # would otherwise keep fresh.
            await _hold(session, node, now, proved, accepted)
            return None
        # node.status is deliberately left alone. A board an operator blocked or
        # retired comes back blocked or retired, since the detection handler
        # derives streaming_allowed from it: resetting it to active here would
        # make a reflash the way to undo an operator's decision.
        node.board_model = request.board_model
        await revoke_tokens(session, request.node_id, reason="reflash")
        # The contact details belonged to whoever set the board up last. A
        # reflash can be a board changing hands, and a row kept across one names
        # the wrong person to an operator reading it as current. The new owner's
        # node reports its own on PUT /v1/nodes/contact, or nobody's is held.
        await delete_contact(session, request.node_id)
        await reregistration.registered(session, request.node_id, now)

    if proved is not None:
        # A statement of its own rather than an attribute of `node`, which may
        # have been read before another registration committed: one that looks
        # unchanged there would not be written.
        await session.execute(update(Node).where(Node.node_id == request.node_id).values(proved_key_fingerprint=proved))
    # Read again now that this transaction holds the write lock: the owner may
    # have chosen on the website since the row was read.
    await session.refresh(node, ["publication", "publication_version", "publication_chosen_at"])
    _apply_agreements(node, request.agreements)
    # Registering is hearing from the node, and priming reads this to decide
    # whether it is online.
    node.last_seen_at = now
    # The version the server holds, which is 1 only for a node it has not seen.
    # Telling a returning board 1 when the server holds 4 gives it a 409 on every
    # frame afterwards.
    version = await upsert_config(session, request.node_id, config)
    node.active_config_version = version
    token = await mint_token(session, request.node_id)
    await session.commit()
    # Registration can change the publication choice, including for blocked
    # nodes. Expire the old policy before the handler can publish this node
    # through the pipeline; a failed transaction must leave the cache alone.
    publication.invalidate()
    return node, way, version, token
