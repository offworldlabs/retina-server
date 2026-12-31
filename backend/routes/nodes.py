"""The v1 node API: prefix, tags, body caps and error taxonomy for the node
endpoints.

The handlers live in the sibling modules mounted below, so that work on one
endpoint never touches another's lines. This module holds only the wiring.

The exception handlers are here rather than in an endpoint module because only
an application can carry one, and this is the module that owns what "the node
API" means.
"""

import json
import re
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from routes.node_claim import router as node_claim_router
from routes.node_config import router as node_config_router
from routes.node_contact import router as node_contact_router
from routes.node_link import router as node_link_router
from routes.node_register import router as node_register_router
from routes.node_responses import NODE_BODY_LIMITS as NODE_BODY_LIMITS
from routes.node_responses import WRONG_MACHINE
from routes.node_schemas import ErrorBody
from routes.node_stream import router as node_stream_router

NODE_PATH_PREFIX = "/v1/nodes"

# The node API's own version, which the generated contract carries and which a
# breaking change has to raise. Not the application's: the rest of this API has
# no consumer holding a version, while the node client and the conformance
# harness are built against a pinned one.
#
# 1.1.2 succeeds the hand-written nodes_api_v1.yml at 1.1.1, and is a patch
# rather than a minor bump because nothing here is new API surface. No endpoint,
# no field, no capability: what the document gained is a description of what the
# server already did and 1.1.1 failed to say, which is the bearer scheme, the
# `x-` retry vocabulary, `Retry-After`, 413, 5XX and 400 on the streaming paths.
# The only declarations it drops are the 429s on registration and configuration,
# and no client can have depended on either, since the server had never emitted
# one. The configuration one is back since 1.8.2, with the limit (86cb6d7cq).
#
# 1.1.3 makes the six coordinate fields of the configuration nullable, so a node
# whose owner cannot supply the geometry can still register. A patch rather than
# a minor bump because the document gained no field a client could read.
#
# 1.1.3 also publishes the configuration schema, built from the same tables the
# validator enforces (86cb6d7he), and the version does not move for it: the
# server accepts and refuses exactly what it did, so there is no change in
# behaviour for a version to describe.
#
# What did change is the document, and not additively. Where `config` was an
# object with no required keys and `additionalProperties: true`, it is now
# fifteen required fields with unknown keys forbidden, and its generated type is
# named NodeConfig where it was Config. So the document narrows, to what this
# server has always enforced, and renames. Two documents therefore carry this
# version and a client cannot tell them apart by it: a payload the earlier one
# called valid, one omitting cpi_s say, the later one rejects, and a client
# regenerated against the later one renames its config type.
# 1.1.4 rewrites what the publication choice means, and nothing else. The
# description on PublicationChoice said "whether the owner chose to publish this
# node's detections", which was never what the server did with the answer: a
# private node's detections are kept, solved against and archived, and what is
# withheld is everything that locates the receiver. A client reading the old
# text would have told its owner they were declining to contribute. A patch
# because the change is wire-visible but not structural — same fields, same
# bounds, same two enum values, same behaviour on both sides.
#
# 1.2.0 adds PUT /v1/nodes/contact, on which a node reports whom to contact
# about it. A minor rather than a patch because it is new surface: an endpoint,
# a schema and a refusal slug a client can now read. Nothing existing moves, so
# a 1.1.4 node stays conformant and simply never calls it.
#
# Contact is not configuration and is not versioned: it is one mutable row per
# node, so nothing here stamps a detection frame.
#
# 1.2.0 also covers the contact document gaining a component of its own, and the
# 401 on that operation no longer borrowing the streaming paths' advice. The
# version tracks the API rather than the document: the wire is byte-identical,
# the server accepts and refuses exactly what it did, and no node changes. What
# moves is what a client generates, since a body published inline yields no
# request model at all under datamodel-code-generator.
#
# The cost is the one 1.1.3 already carries and states: two documents share this
# version and a client cannot tell them apart by it. Accepted knowingly, and the
# only consumer that generates from this file regenerates on the file rather
# than on the version.
#
# 1.2.1 adds `country` to the contact document, an ISO 3166-1 alpha-2 code that
# says where the phone number beside it is dialable from. Optional and nullable
# like the rest, so a 1.2.0 node stays conformant and simply never sends it.
#
# A patch by decision rather than by the test the notes above apply: a field a
# client can read is the thing they call new surface, and on that test this
# would be 1.3.0. Recorded so the block stays honest with itself, and because
# nothing about the choice is load-bearing — the field is optional either way,
# and no node behaves differently for the number in front of it.
#
# 1.2.2 makes `tx_callsign` nullable, so a node whose owner cannot name the
# illuminator can register without one being invented for it. A patch on the
# test 1.1.3 applied to the same change on the coordinates: the document gains
# no field a client can read, and what a client generating from it sees is a
# type widening on a field it already had.
#
# The empty string stays refused. Null is the one way to say the illuminator is
# unnamed, which is what keeps a stored name distinguishable from its absence.
#
# 1.3.0 adds /v1/nodes/claim, on which a node offers the address that owns it and
# reads where that claim stands. A minor rather than a patch because it is new
# surface on every count the 1.2.0 note applies: three operations, a request
# schema, a response schema and a refusal slug a client can now read. Nothing
# existing moves, so a 1.2.2 node stays conformant and simply never calls it.
#
# It also adds the one response under this prefix that does not wear `Error`.
# The 409 on the PUT carries `ClaimResponse`, because a client whose node has
# acquired an owner cannot correct its request, only reconcile, and what it
# needs is the address that won rather than the name of a field. The taxonomy in
# routes/node_responses.py states the exception where it is defined.
#
# 1.4.0 repeats the claim state on `HeartbeatResponse` and `ContactResponse`.
# The beat is the one channel that is live whether or not anything else is, and
# it is how a release performed in the dashboard reaches a node that stopped
# polling the claim endpoint the day its setup page closed. `node_ref`,
# `config_stale` and `streaming_allowed` are carried there for the same reason.
#
# A minor, not the patch 1.2.1 took for `country`. That precedent does not
# transfer: `country` was optional and nullable, and its own note says nothing
# about the choice was load-bearing because the field was optional either way.
# These three are required. The conformance harness validates against a pinned
# version, and a document whose responses gained required fields is one it can
# tell apart from its predecessor, which is exactly what a version is for.
#
# What it must not be is 1.3.0. That would put two documents at one version a
# client cannot tell apart, which is the cost 1.1.3 records having paid once.
# 1.5.0 adds the optional `adsb` column to `DetectionFrame`: the node's own
# correlation with the position it was made at (`AdsbTag`).  A hex-only node
# omits it and is unchanged; a node that sends it gives the server, and
# everything the server mirrors to, a fix for the detection that no aircraft
# cache has to supply.
#
# It also makes `adsb_hex` optional and deprecated, since `adsb` carries the
# same hex.  Relaxing a required request field breaks no client, and the cost
# a node pays for the change is the one `adsb` already imposes: a server below
# 1.5.0 refuses both a frame carrying `adsb` and one without `adsb_hex`.  A
# node that sends both columns must have them agree entry for entry.
#
# 1.5.1 says on the heartbeat that its diagnostic fields are stored, with
# `errors` kept across beats, for operators to read. Prose only, and a patch as
# 1.1.4 was for the same kind of change: nothing on the wire moves, but a node
# author is owed the fact that what the node sends is retained.
#
# 1.5.2 corrects `AdsbTag.alt`, which it called barometric.  A node sends the
# geometric altitude where its receiver reports one and the barometric one
# otherwise, and always has; only the prose moves.
#
# 1.6.0 adds the node's own tracker to `DetectionFrame`: `tracker` names the
# tracker process, and `tracks` lists its confirmed tracks, each naming the
# detection it took this frame by index into the frame's arrays.  The server
# keys a track on (node, run, id).  It also adds `retina_tracker` to the
# heartbeat's `versions`.  A minor because every addition is optional: a 1.4.0
# or 1.5.x node stays conformant and simply sends no tracks.
#
# 1.6.1 stops `PublicationChoice` promising that an owner or admin can override
# the choice from the dashboard, which the server no longer offers: what a node
# sends stands until it registers again. Prose only, a patch as 1.5.1 was.
#
# 1.7.0 adds nine hardware descriptors to `NodeConfig`: `sdr_model`,
# `gain_reduction_db` as `[reference, surveillance]`, `lna_state`,
# `antenna_model`, `antenna_gain_dbi`, `antenna_polarisation`,
# `feedline_loss_db`, `local_adsb_receiver` and `notch_filters` as `[dab, rf]`.
# Each is optional and nullable, and absent means what null means: unknown. One
# that is sent is checked like any other field and refuses the whole
# configuration when out of bounds, which is why the bounds are wide conformance
# limits rather than plausible ranges. The fifteen existing fields stay
# required, and an unknown key is still refused.
#
# A minor, as 1.6.0 was, because every addition is optional: nothing a 1.6 node
# sends changes meaning, so its configuration validates as it did and reads as
# hardware unknown.
#
# A node that sends any of the nine to a server older than 1.7.0 is refused 400
# `unknown field`, so servers move to 1.7.0 before nodes send them.
#
# 1.7.1 says on registration's `403` and in its description that a node already
# registered registers again only once its owner or an administrator has
# allowed it, or once it has no verified owner and has been silent for a while,
# and drops the `403` for a node holding a valid token. Prose only, a patch as
# 1.6.1 was: nothing on the wire moves.
#
# 1.8.0 adds two optional request headers to registration,
# `Retina-Node-Timestamp` and `Retina-Node-Signature`, with which a node signs
# its registration with its device key, and adds a signature that does not
# verify or is missing where one is needed to the reasons for the shared `403`.
# A minor, as 1.7.0 was, because both headers are optional: a 1.7 node sends
# neither and stays conformant. A server older than 1.8.0 ignores them, so a
# node may send them before servers move.
#
# 1.8.1 says on `PublicationChoice` that a choice its owner has made on the
# website stands when the node registers again, and that what the node sends is
# then not applied; until then what a node sends stands until it registers
# again, as before. Prose only, a patch as 1.6.1 was: nothing on the wire moves.
#
# 1.8.2 publishes the `429` that `PUT /v1/nodes/config` answers past 30
# configurations a minute from one node, with `Retry-After`, as detection and
# heartbeat have had it from the start. A patch, as 1.7.1 was: no field moves,
# and a node sends its configuration when it changes or when it is asked to,
# which is far less often than that.
#
# It also says that text with an unpaired surrogate, which no store takes, is
# refused with a `400` `invalid_body` that names its field, on every operation
# that takes a body, and that a network can register 500 different nodes a day,
# past which it gets the `403` every refused registration gets.
#
# 1.9.0 adds the way in for a node that is a program on its owner's computer: a
# desktop, whose id starts with `dsk`. Three operations under /v1/nodes/link,
# with which it asks for a code, polls until its owner has confirmed it on the
# site, and registers, and a header, `Retina-Machine-Id`, which it sends with
# its token, with the `403` `wrong_machine` for a token used on another
# computer. A minor, as 1.3.0 was for the claim: new surface, and nothing that
# exists moves. A node with a `ret` id registers as it did, leaves the header
# out and is never answered with that `403`, so a 1.8 node stays conformant.
#
# The three answer 404 on a server that has linking switched off, as an older
# server does, so a computer may ask before servers move.
NODE_API_VERSION = "1.9.0"

# Unpaired surrogates reach parsed JSON in three ways, and a body with none of
# these bytes has none: as an escape, as the three bytes from ED on that
# json.loads lets through, and in UTF-16 or UTF-32, where every body has zeros.
# Single bytes, since those are searched for many times faster than pairs.
_SURROGATE_SIGNS = (b"\\", b"\xed", b"\x00")
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _unstorable_text(body: bytes) -> tuple[str | int, ...] | None:
    """Where the first text in a JSON body that cannot be stored is, or None.

    JSON can spell one half of a surrogate pair without the other, and the string
    it parses to has no UTF-8 form: SQLite does not take it, and no answer can
    repeat it. A whole pair parses to one ordinary character.

    Detections come at the fleet's frame rate, so a frame costs three searches
    through its bytes, and is parsed here only if one of them finds something. A
    body that is not JSON is left for the parser after this one to refuse.
    """
    if not any(sign in body for sign in _SURROGATE_SIGNS):
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    except RecursionError:
        # Too deep to look through, and far deeper than anything read here.
        return ()
    # A stack of its own, for the same depth. Each entry's path is a link to the
    # one it lies in, and is written out only for the one that is found.
    pending: list[tuple[Any, tuple | None]] = [(parsed, None)]
    while pending:
        value, path = pending.pop()
        if isinstance(value, str) and _SURROGATE.search(value):
            found: list[str | int] = []
            while path is not None:
                path, part = path
                found.append(part)
            return tuple(reversed(found))
        if isinstance(value, dict):
            for key, child in reversed(value.items()):
                pending += [(child, (path, key)), (key, (path, key))]
        elif isinstance(value, list):
            pending += [(value[index], (path, index)) for index in reversed(range(len(value)))]
    return None


async def _refuse_unstorable_text(request: Request) -> None:
    """Refuse a body holding text that cannot be stored, naming its field.

    On the prefix, so an operation added under it has this without asking. It
    runs before the bearer or a node_id is looked at, so everybody gets the same
    answer, and it raises what a body that fails its schema raises, so that
    `_validation_refusal` renders both.
    """
    where = _unstorable_text(await request.body())
    if where is not None:
        raise RequestValidationError([{"type": "unpaired_surrogate", "loc": ("body", *where), "msg": "Not storable"}])


# No tag here: each sub-router carries the contract's own grouping, since those
# are what a generated client is built around.
router = APIRouter(prefix=NODE_PATH_PREFIX, dependencies=[Depends(_refuse_unstorable_text)])

# Tag order and prose for the published contract, in the order a node meets them.
NODE_API_TAGS = [
    {"name": "registration", "description": "One-off handshake that mints the node's bearer token."},
    {"name": "streaming", "description": "The hot path, plus the liveness signal that runs alongside it."},
    {"name": "configuration", "description": "Receiver and transmitter geometry, versioned by the server."},
    {"name": "contact", "description": "Whom to contact about the node, reported by the node itself."},
    {"name": "claim", "description": "The address that owns the node, and where its claim stands."},
]

# Where the contract is served, for the client generated from it. Declared here
# rather than on the FastAPI application, which would point the interactive docs
# of every local and test process at production.
#
# The paths in this document carry the `/v1` themselves, so these are origins:
# nginx proxies `location /` straight through on the api vhost, and the
# resulting URL is the one the frozen contract described as a `/v1` server
# joined to a `/nodes/...` path.
NODE_API_SERVERS = [
    {"url": "https://api.retina.fm", "description": "Production ingest."},
    {"url": "https://staging-api.retina.fm", "description": "Staging ingest."},
]

router.include_router(node_register_router)
router.include_router(node_link_router)
# Every operation here takes a bearer, and any bearer can be refused this way
# (services/node_auth.py), so it is said once.
for bearer_router in (node_config_router, node_contact_router, node_claim_router, node_stream_router):
    router.include_router(bearer_router, responses={403: WRONG_MACHINE})

# NODE_BODY_LIMITS itself is first-class in routes/node_responses.py, where the
# endpoint modules above can also reach it without a cycle back through
# this module. Imported here (explicit self-alias, so the re-export is not
# read as an unused import) for main.py's LimitUploadSize middleware and for
# tests, both of which already know this module as where the node API's wiring
# lives.


# ── The error taxonomy ───────────────────────────────────────────────────────
#
# Every refusal under the prefix carries the contract's `Error`, whose required
# key is `error`. Two framework responses were reaching the wire unconverted:
# the 401 `bearer_node` raises, and the 422 a request model raises before any
# handler runs. Both are `{"detail": ...}`, which the node client reads as an
# unknown error, and the 422 is not even a status the contract declares.
#
# Scoped to the prefix rather than global, and the delegation below is what
# scopes it: the rest of this API is not written to this taxonomy and its
# callers parse FastAPI's shape.

# `Error.error`'s and `Error.detail`'s bounds, which ErrorBody enforces.
_MAX_ERROR = 64
_MAX_DETAIL = 512

# A slug the taxonomy can use as-is. Starlette's own detail is prose ("Not
# Found"), so the status phrase is used for those instead.
_SLUG = re.compile(r"[a-z][a-z0-9_]*")

# FastAPI's own detail when a request body cannot be read at all: a transport
# failure such as a client disconnecting mid-upload, not a JSON syntax error
# (which raises RequestValidationError and lands in _validation_refusal
# instead). Confirmed in fastapi.routing.get_request_handler, whose bare
# `except Exception` around the body read wraps anything but HTTPException and
# json.JSONDecodeError in this exact prose, as HTTPException(400, ...). It has
# spaces and capitals, so it never matches _SLUG, and the taxonomy's own
# fallback would then publish an undocumented `bad_request`. A node's remedy is
# the same as for a body that failed the schema, so it wears that slug instead.
_BODY_READ_FAILURE = "There was an error parsing the body"


def is_node_path(path: str) -> bool:
    """Exact match or a "/"-bounded prefix, not a bare startswith: the latter
    would also match a hypothetical /v1/nodesXYZ, which is not this API.

    A pure string predicate, shared with scripts/generate_openapi.py, which
    filters the generated document's paths down to the node API with this same
    rule rather than its own copy: the published scope and the runtime scope
    are one thing, not two that can drift apart.
    """
    return path == NODE_PATH_PREFIX or path.startswith(NODE_PATH_PREFIX + "/")


def _under_the_node_api(request: Request) -> bool:
    # scope["path"] rather than request.url.path, for the reason LimitUploadSize
    # gives: the latter rebuilds and reparses a URL object per request.
    return is_node_path(request.scope["path"])


def _body(error: str, detail: str | None = None) -> dict[str, Any]:
    """The contract's `Error`, built through the model so its bounds apply."""
    return ErrorBody(error=error[:_MAX_ERROR], detail=detail).model_dump()


def _field(exc: RequestValidationError) -> str:
    """The first offending field's path, and nothing else.

    Deliberately not the message, the input, or pydantic's documentation URL,
    all three of which FastAPI's own rendering includes. The registration
    handler's refusals are opaque so that a caller cannot learn which node
    identities exist, and this runs ahead of identity resolution, so a body that
    said more than which key was wrong would be the one place that leaked. An
    unknown key is also caller-supplied text, and echoing it back unbounded is
    how a 400 becomes a 500 (see the same truncation in routes/node_register.py).
    So is echoing a part of it that has no UTF-8 form, which is escaped here.
    """
    first = exc.errors()[0]
    if first.get("type") == "json_invalid":
        # The location is a byte offset into a body that did not parse, which
        # names nothing a node can act on.
        return "body"
    location = first.get("loc", ())
    # The leading "body" is the same on every one of these and says nothing:
    # none of these endpoints declares a query or path parameter.
    if location and location[0] == "body":
        location = location[1:]
    path = ".".join(str(part) for part in location)
    return path.encode("utf-8", "backslashreplace").decode()[:_MAX_DETAIL] or "body"


async def _validation_refusal(request: Request, exc: RequestValidationError) -> JSONResponse:
    """A malformed body is a 400 in the taxonomy rather than FastAPI's 422.

    `invalid_body` rather than the `invalid_config` the handlers raise, because
    the two are different faults and a node should be able to tell them apart: a
    node told `invalid_config` by a mis-serialised detection frame would resend
    a configuration that was never the problem. On registration both are 400,
    which is what the contract's "configuration or agreement records failed
    validation" asks for — that sentence used to have two answers, since a bad
    config value reached the handler and a malformed `agreements` block did not.

    Outside the prefix it is FastAPI's 422 without `input` and `ctx`, which can
    hold NaN, a lone surrogate or megabytes of the caller's own body.
    """
    if not _under_the_node_api(request):
        detail = [{"type": e["type"], "loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        body = json.dumps({"detail": detail}, ensure_ascii=True, allow_nan=False)
        return Response(body, status_code=422, media_type="application/json")
    return JSONResponse(_body("invalid_body", _field(exc)), status_code=400)


async def _http_refusal(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Anything raising a bare HTTPException under the prefix, chiefly the 401.

    Covers Starlette's own 404 and 405 as well as `bearer_node`, so a node that
    holds a path this server no longer routes is answered in the shape it parses
    rather than in prose. Also covers FastAPI's own body-read failure, which is
    prose too and is remapped onto `invalid_body` rather than left to the
    generic status-phrase fallback.
    """
    if not _under_the_node_api(request):
        return await http_exception_handler(request, exc)
    detail = exc.detail if isinstance(exc.detail, str) else ""
    if exc.status_code == 400 and detail == _BODY_READ_FAILURE:
        slug = "invalid_body"
    else:
        slug = detail if _SLUG.fullmatch(detail) else _status_slug(exc.status_code)
    return JSONResponse(_body(slug), status_code=exc.status_code, headers=exc.headers)


async def _server_error(request: Request, exc: Exception) -> Response:
    """An exception nothing else here caught: not an `HTTPException`, not a
    validation error, just whatever a handler or its dependencies raised.

    Registered against bare `Exception`, which Starlette routes to
    `ServerErrorMiddleware` rather than the `ExceptionMiddleware` the two
    handlers above sit on. That middleware always re-raises the original
    exception once whatever is returned here has been sent, so the traceback
    still reaches the server log exactly as an uncaught exception's would; this
    handler does not need to log it again.

    Delegating outside the prefix is not a call to a FastAPI handler the way the
    other two delegate, because there is no handler for "nothing was
    registered" to call: that is `ServerErrorMiddleware`'s own default response,
    reproduced here rather than invoked. A bare re-raise would seem the more
    direct mirror of it, but `ServerErrorMiddleware` only sends that default
    when no handler is installed at all; once this one is, raising from inside
    it skips the send entirely and leaves the caller with a body-less,
    header-less 500 instead of the plain-text one it gets today.
    """
    if not _under_the_node_api(request):
        return PlainTextResponse("Internal Server Error", status_code=500)
    return JSONResponse(_body("internal"), status_code=500)


def _status_slug(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase.lower().replace(" ", "_")
    except ValueError:
        return "error"


def install_error_handlers(app: FastAPI) -> None:
    """Put the taxonomy in front of the framework responses that escape it.

    Registered on the application because an APIRouter cannot carry an exception
    handler: by the time one runs, the router that would have scoped it is no
    longer in the picture. All three handlers therefore delegate to, or
    reproduce, the framework's own behaviour for anything outside the prefix.
    """
    app.add_exception_handler(RequestValidationError, _validation_refusal)
    app.add_exception_handler(StarletteHTTPException, _http_refusal)
    app.add_exception_handler(Exception, _server_error)
