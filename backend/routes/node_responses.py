"""What the node endpoints publish for each failure, and the `x-` vocabulary.

The generated OpenAPI schema is the node API's wire contract (86cb2d059). A
schema carries shapes and status codes but not behaviour, and the half a node
acts on is behaviour: whether a refusal may be retried, and whether retrying can
ever help. That half lives here, on the response object it describes, so it
cannot drift from the route that raises it. A separate document saying "never
retry a 403" goes stale the moment something else starts raising 403.

`API_DESCRIPTION` below is the application's OpenAPI description, and so the
published contract's, which is where the vocabulary is defined for a reader.
"""

from typing import Any

from routes.node_schemas import ClaimResponse, ErrorBody

# `x-retry` values. The question they answer is narrow on purpose: may the node
# send this identical request again, and when.
RETRY_NEVER = "never"
RETRY_AFTER_HEADER = "retry-after"
RETRY_BACKOFF = "backoff"

# Per-path request body caps: 8 KiB for registration, heartbeat and
# configuration, 64 KiB for a detection frame, 2 KiB or less for the rest.
# Published per operation as `x-max-body-bytes` (see the routes' `openapi_extra`) so a
# node author can read the number off the contract rather than discover it by
# testing. Keys are full app paths, since the contract's server URL already
# carries the `/v1` prefix.
#
# Defined here rather than in routes/nodes.py, which is where the taxonomy and
# the router live: the endpoint modules need this to annotate their own
# routes, and routes/nodes.py imports those modules, so a definition there
# would be a cycle. routes/nodes.py re-exports it for main.py's
# LimitUploadSize middleware.
NODE_BODY_LIMITS: dict[str, int] = {
    "/v1/nodes/register": 8 * 1024,
    "/v1/nodes/link": 2 * 1024,
    "/v1/nodes/link/poll": 1024,
    "/v1/nodes/link/register": 8 * 1024,
    "/v1/nodes/config": 8 * 1024,
    "/v1/nodes/heartbeat": 8 * 1024,
    "/v1/nodes/detection": 64 * 1024,
    "/v1/nodes/contact": 2 * 1024,
    "/v1/nodes/claim": 2 * 1024,
    # The resend takes no body. Capped anyway because the middleware matches on
    # the exact path and an unlisted one falls back to the 5 MB global cap, so
    # an absence here is a hole rather than an omission.
    "/v1/nodes/claim/resend": 2 * 1024,
}

API_DESCRIPTION = """\
The RETINA server's HTTP API. The paths under `/v1/nodes` are the RETINA node
ingest contract, generated from the server and versioned as a unit; everything
else is internal to the map, the dashboard and the admin surfaces. The tower
search this app was named for now lives in tower-finder-service, which every
vhost reaches directly through nginx.

## Error taxonomy

Every refusal under `/v1/nodes` carries `Error`, whose required key is `error`
and whose optional `detail` names a field rather than describing it. The rest of
this API answers in FastAPI's `{"detail": ...}`, which its own callers parse.

| Status | Means |
|---|---|
| `400` | The body was refused. `invalid_config` for a configuration that failed validation, `invalid_contact` for contact details that failed it, `invalid_claim` for an address that failed it, `invalid_body` for a body that failed the schema or holds text that cannot be stored (an unpaired surrogate, such as `"\\ud800"`) |
| `401` | The bearer token is bad, revoked or expired |
| `403` | Registration refused, without saying why. For a desktop also `link_invalid` or `desktop_limit`, when it registers, and `wrong_machine`, its token used on another computer |
| `404` | `not_found`: this server does not link computers |
| `409` | The frame names a `config_version` this server never issued, or the node already has an owner |
| `413` | The body exceeded the cap for its path |
| `429` | Rate limited |
| `503` | `mail_unavailable`: this server cannot send mail, so nothing was sent and nothing was recorded. `unavailable`: a computer could not be linked just now, and nothing was recorded |

One refusal does not carry `Error`, and it is the only one: the `409` on
`PUT /v1/nodes/claim` answers with `ClaimResponse` instead. Nothing the node can
change makes that request succeed, so what it needs is not a slug naming the
field it got wrong but the address that already owns the node, which it
reconciles against without a second call. Every other refusal under this prefix
wears `Error`.

Registration's `403` is deliberately opaque: unknown device, not yet accepted by Mender, a
signature that does not verify or is missing where one is needed, registered and
not yet allowed to register again, and in cooldown are one response, at one
latency, with one `Retry-After`. Registration is limited per `node_id` and
answers that same `403` rather than a `429`, since a distinct status would
confirm to an unauthenticated caller that the identity it named is one the
server tracks.

A path under the prefix this server does not route, or a routed one called with
the wrong method, answers in this same taxonomy too, as `{"error": "not_found"}`
or `{"error": "method_not_allowed"}` respectively. Neither is a per-operation
response, so neither is declared on any individual operation below, apart from
the `404` on the three that link a computer, which a server can have switched off.

## Retry semantics: `x-retry` and `x-terminal`

OpenAPI has no vocabulary for either, so these two extensions are invented here
and carried on the response object. A node acts on a field rather than on
someone's reading of a paragraph.

`x-retry` says what may be done with the identical request:

| Value | Meaning |
|---|---|
| `never` | Resending it unchanged cannot succeed. Something has to change first, and the response's description says what |
| `retry-after` | Honour the `Retry-After` header, then retry, backing off with jitter |
| `backoff` | Retry with exponential backoff and jitter |

`x-terminal: true` says the condition will not clear by anything the node can do:
it needs an operator, or the owner of a desktop. Only a refused credential is
terminal, a token that is dead or one used on another computer than its own, and
the responses that carry it are the cases where continuing to retry makes things
worse.

## Body cap: `x-max-body-bytes`

Each operation carries `x-max-body-bytes`: the `Content-Length` ceiling checked
ahead of parsing, past which the request answers `413`. Declared on the
operation rather than the response, since it describes what the operation
accepts rather than how to react to a refusal.
"""


def _response(
    description: str,
    *,
    retry: str,
    terminal: bool = False,
    headers: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One `Error` response, annotated. FastAPI merges unknown keys verbatim."""
    response: dict[str, Any] = {
        "model": ErrorBody,
        "description": description,
        "x-retry": retry,
        "x-terminal": terminal,
    }
    if headers is not None:
        response["headers"] = headers
    return response


RETRY_AFTER = {
    "Retry-After": {
        "description": "Seconds to wait before retrying. Honour it, then back off with jitter.",
        "required": True,
        "schema": {"type": "integer", "minimum": 0, "maximum": 86400},
    }
}

UNAUTHORIZED = _response(
    "Token bad, revoked or expired. Stop streaming, surface it locally, and keep heartbeating. "
    "Do not re-register: recovering a token needs an operator to reactivate the node, and treating "
    "a 401 as the trigger turns a deliberate revocation into a registration storm.",
    retry=RETRY_NEVER,
    terminal=True,
)

WRONG_MACHINE = _response(
    "`wrong_machine`, and only to a desktop, a node whose id starts with `dsk`: the "
    "`Retina-Machine-Id` header is missing, or names another computer than the one the node was "
    "linked on, as it does once the node's files have been copied. Nothing was recorded, and the "
    "token stays good on its own computer. Stop sending, keep the identity where it is, and say "
    "that this node was linked on another computer. To use this computer, ask for a code of its own "
    "with `POST /v1/nodes/link`, and only when somebody asks for it.",
    retry=RETRY_NEVER,
    terminal=True,
)

UNAUTHORIZED_CONTACT = _response(
    "Token bad, revoked or expired. Surface it locally and leave the details unsent: they are sent "
    "again whenever they change, so nothing is lost by waiting for a credential. Do not re-register, "
    "for the reason detection and heartbeat give on their own 401s.",
    retry=RETRY_NEVER,
    terminal=True,
)

RATE_LIMITED = _response(
    "Rate limited, per token and per endpoint. The skipped frames are best dropped rather than "
    "accumulated: a frame delivered late carries an old timestamp and is rejected by the "
    "association gate rather than paired against whatever is current.",
    retry=RETRY_AFTER_HEADER,
    headers=RETRY_AFTER,
)

RATE_LIMITED_CONFIG = _response(
    "Rate limited, per node, at 30 configurations a minute. Nothing was stored, and streaming goes on as "
    "before. Send the configuration again once `Retry-After` has passed, as it stands by then.",
    retry=RETRY_AFTER_HEADER,
    headers=RETRY_AFTER,
)

TOO_LARGE = _response(
    "The body exceeded this path's cap, which is checked from `Content-Length` before parsing. "
    "Per-field bounds in the schemas do not make this unreachable: `HeartbeatRequest.errors` alone "
    "permits 16 KiB of strings, `RegisterRequest.config` carries no bound at all, and JSON puts no "
    "length limit on a number's text, so a schema-valid body can still exceed it.",
    retry=RETRY_NEVER,
)

SERVER_ERROR = _response(
    "Server side, though a 502 or 504 is the edge's own response rather than the origin's, and carries "
    "whatever body that gateway sends instead of this `Error`. Abandon the request and retry, backing "
    "off with jitter if it persists: on detection and heartbeat that retry is the node's next frame or "
    "beat rather than a resend of this one, while registration and configuration retry the identical body.",
    retry=RETRY_BACKOFF,
)


def _refused_body(what: str) -> dict[str, Any]:
    """The 400 a body earns, whichever half of it failed.

    Two slugs rather than one, because they are different faults and a node
    should be able to tell them apart: one told `invalid_config` by a
    mis-serialised frame would resend a configuration that was never at fault.
    """
    return _response(
        f"{what} Text with an unpaired surrogate cannot be stored and is `invalid_body` in any field. "
        "`detail` names the offending field and nothing else, so retina-gui can put the "
        "message next to the input it belongs to. Retrying unchanged will not help.",
        retry=RETRY_NEVER,
    )


INVALID_REGISTRATION = _refused_body(
    "The configuration or the agreement records failed validation: `invalid_config` for a "
    "configuration value out of range, `invalid_body` for anything that failed the schema."
)

INVALID_CONFIG = _refused_body(
    "The configuration failed validation, as `invalid_config`. A body that is not JSON at all "
    "lands here too, since the remedy is the same."
)

INVALID_CONTACT = _refused_body(
    "The contact details failed validation, as `invalid_contact`. A body that is not JSON at all "
    "lands here too, since the remedy is the same."
)

INVALID_FRAME = _refused_body("The frame failed the schema, as `invalid_body`.")

INVALID_BEAT = _refused_body("The heartbeat failed the schema, as `invalid_body`.")

REGISTRATION_REFUSED = _response(
    "Refused, without saying why. Unknown device, not yet accepted by Mender, a signature that does "
    "not verify or is missing where one is needed, and an identity in cooldown are one response, at "
    "one latency, with one `Retry-After`. A node that is already registered gets it too until its owner "
    "allows it to register again on the node's page in the dashboard, or an administrator does, or, "
    "for a node with no verified owner, until it has been silent for a while. It is also the normal "
    "answer while Mender acceptance is pending, and the answer to a node registering too often, so a "
    "node that has just been flashed should expect it and keep retrying.",
    retry=RETRY_AFTER_HEADER,
    headers=RETRY_AFTER,
)

UNKNOWN_CONFIG_VERSION = _response(
    "Unknown `config_version`: this server never issued it, so the frame cannot be interpreted. "
    "`PUT /v1/nodes/config`, adopt the version that comes back, then resume. A version the server "
    "issued and has since replaced is not this, and those frames are accepted with `config_stale` "
    "set instead.",
    retry=RETRY_NEVER,
)


INVALID_CLAIM = _refused_body(
    "The address failed validation, as `invalid_claim`. A body that is not JSON at all lands here "
    "too, since the remedy is the same."
)

UNAUTHORIZED_CLAIM = _response(
    "Token bad, revoked or expired. Surface it locally and leave the address unsent: nothing is lost "
    "by waiting for a credential, since an address can be offered at any point in a node's life. Do "
    "not re-register, for the reason detection and heartbeat give on their own 401s.",
    retry=RETRY_NEVER,
    terminal=True,
)

# The `Retry-After` on a claim refused because this server cannot send mail.
# Not a countdown to anything: mail comes back when somebody configures it on
# the server, which nothing the node does can hasten and nothing here can
# predict. Five minutes paces a node that retries on its own without leaving a
# person at a setup page waiting long once it is fixed, and a node offers its
# address again at every configuration sync anyway.
MAIL_UNAVAILABLE_RETRY_AFTER_S = 300

MAIL_UNAVAILABLE = _response(
    "`mail_unavailable`: this server cannot send mail, so it did not start the claim, and recorded "
    "nothing, neither an address nor a link. The claim stands as it did before the call. `pending` "
    "would have somebody watch an inbox nothing is coming to, so say instead that the server cannot "
    "send mail right now, and send the request again after `Retry-After`. Not terminal: it clears once "
    "mail is configured on the server, and asking again costs nothing in the meantime.",
    retry=RETRY_AFTER_HEADER,
    headers=RETRY_AFTER,
)

MAIL_UNAVAILABLE_RESEND = _response(
    "`mail_unavailable`: this server cannot send mail, so nothing was sent and nothing changed. A "
    "link already sent, if one is still live, keeps working. Say that the server cannot send mail "
    "right now, and ask again after `Retry-After`. Not terminal: it clears once mail is configured "
    "on the server, and asking again costs nothing in the meantime.",
    retry=RETRY_AFTER_HEADER,
    headers=RETRY_AFTER,
)

ALREADY_CLAIMED = {
    "model": ClaimResponse,
    "description": (
        "The node already has an owner, so there is nothing for this call to do: a nomination names "
        "an address that is not theirs, and a resend would mail a link for a claim already settled. "
        "Nothing was written. The body is a `ClaimResponse` rather than an `Error`: this is the one "
        "refusal a node reconciles from rather than corrects, so it carries the state and the "
        "address that won. A node that believed itself unclaimed should adopt what this says and "
        "stop offering to claim. Releasing is the owner's to do, from the dashboard, and cannot be "
        "done from here. A desktop always gets it: its owner is the account that linked it."
    ),
    "x-retry": RETRY_NEVER,
    "x-terminal": False,
}

# ── Linking a computer ───────────────────────────────────────────────────────

LINK_NOT_FOUND = _response(
    "`not_found`: this server does not link computers. Say so, and ask again only when somebody at the computer does.",
    retry=RETRY_NEVER,
)

INVALID_LINK_BODY = _refused_body("The body failed the schema, as `invalid_body`.")

INVALID_LINK_REGISTRATION = _refused_body(
    "`invalid_body` for anything that failed the schema, or `invalid_config` for a configuration value "
    "out of range, which is only looked at once the code has been found good. The approval stays good: "
    "correct the value and register again with the same code."
)

LINK_REFUSED = _response(
    "`link_invalid`: the code is no good for registering, and this does not say why. It is unknown, not "
    "approved, more than 24 hours past its approval, used already, or another computer's, or what "
    "its owner chose can no longer be done. Forget the code, and ask for a new one when somebody "
    "wants to link this computer. `desktop_limit`: the owner has as many desktops as an account may "
    "have. Say so. The approval stays good for its 24 hours, so registering again with the same code "
    "works once they have unlinked one.",
    retry=RETRY_NEVER,
)

LINK_RATE_LIMITED = _response(
    "`rate_limited`: too many calls from this network address, or, when asking for a code, too many codes "
    "still waiting for an answer. Nothing was recorded, and a code already given stays as good as it was.",
    retry=RETRY_AFTER_HEADER,
    headers=RETRY_AFTER,
)

LINK_UNAVAILABLE = _response(
    "`unavailable`: the server could not do this just now. Nothing was recorded, and a code already given "
    "stays as good as it was. Send the same request again after `Retry-After`.",
    retry=RETRY_AFTER_HEADER,
    headers=RETRY_AFTER,
)
