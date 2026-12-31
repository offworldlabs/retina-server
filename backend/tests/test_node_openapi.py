"""The generated node contract, and the properties that make it worth trusting.

`contracts/nodes-v1.openapi.yaml` is the wire contract: the node client and the
conformance harness are independent implementations of it. It is generated
rather than authored, so what wants testing is not its content but that it
still says what the server does — that nothing is published which no request can
reach, and that nothing the server enforces is quietly dropped on the way out.

The first test here is the same assertion CI makes. It is duplicated
deliberately: finding a stale contract at `pytest` time is a regeneration, and
finding it in CI is a round trip.
"""

import math

import pytest
import yaml

from routes.nodes import NODE_API_SERVERS, NODE_API_VERSION
from scripts.generate_openapi import CONTRACT_PATH, contract, render
from services.node_config import (
    _NULLABLE,
    _NULLABLE_BEAM,
    _NULLABLE_CALLSIGN,
    _NUMERIC_BOUNDS,
    _REQUIRED,
    numeric_branch,
)
from services.node_config_store import HARDWARE_FIELDS

FRAME = {
    "t": 1753900000.123,
    "seq": 0,
    "boot_id": "k3n8v2qp71ab",
    "config_version": 1,
    "delay": [],
    "doppler": [],
    "snr": [],
    "adsb_hex": [],
}

# Every operationId the contract has published: the four the frozen 1.1.1
# document carried, plus 1.2.0's `putContact`, 1.3.0's three claim operations
# and 1.9.0's three for linking a computer. A generated client turns these into method names, so they are as
# much part of the contract as any field.
OPERATION_IDS = {
    ("/v1/nodes/register", "post"): "registerNode",
    ("/v1/nodes/link", "post"): "startNodeLink",
    ("/v1/nodes/link/poll", "post"): "pollNodeLink",
    ("/v1/nodes/link/register", "post"): "registerLinkedNode",
    ("/v1/nodes/detection", "post"): "postDetection",
    ("/v1/nodes/heartbeat", "post"): "postHeartbeat",
    ("/v1/nodes/config", "put"): "putConfig",
    ("/v1/nodes/contact", "put"): "putContact",
    ("/v1/nodes/claim", "put"): "putClaim",
    ("/v1/nodes/claim", "get"): "getClaim",
    ("/v1/nodes/claim/resend", "post"): "resendClaim",
}

# The ones a node calls before it has a token, to get one.
UNAUTHENTICATED = {operation for operation in OPERATION_IDS if operation[0].endswith(("/register", "/link", "/poll"))}

X_RETRY_VALUES = {"never", "retry-after", "backoff"}


@pytest.fixture(scope="module")
def document():
    return contract()


def _operations(document):
    for path, methods in document["paths"].items():
        for method, operation in methods.items():
            yield path, method, operation


def _error_responses(document):
    for path, method, operation in _operations(document):
        for status, response in operation["responses"].items():
            if not status.startswith("2"):
                yield f"{method.upper()} {path} {status}", response


def _pydantic_bound_leaks(node, path=""):
    """Every `ge`/`le` key reachable from `node`, each paired with the schema
    path that carries it.

    Walks dicts and lists rather than matching the rendered text against a
    fixed indent, so a leak inside a nested branch (an `anyOf` alternative,
    say) is found at whatever depth it sits at rather than only where a flat
    string match happens to look.
    """
    if isinstance(node, dict):
        for key in ("ge", "le"):
            if key in node:
                yield f"{path}.{key}" if path else key
        for name, value in node.items():
            yield from _pydantic_bound_leaks(value, f"{path}.{name}" if path else name)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _pydantic_bound_leaks(item, f"{path}[{index}]")


# ── the gate ─────────────────────────────────────────────────────────────────


def test_the_committed_contract_is_what_the_routes_generate(document):
    """The whole of what makes generated-as-truth safe.

    Without this the committed file could be hand-edited to match a change
    instead of the change being noticed, which is the failure the hand-written
    contract had and the reason it was retired.
    """
    assert CONTRACT_PATH.read_text() == render(document), (
        f"{CONTRACT_PATH} is stale. Regenerate it in this commit: just contract"
    )


def test_the_contract_carries_the_node_apis_own_version(document):
    assert document["info"]["version"] == NODE_API_VERSION


def test_it_describes_the_five_node_endpoints_and_nothing_else(document):
    assert {(path, method) for path, method, _ in _operations(document)} == set(OPERATION_IDS)


def test_the_servers_are_origins_and_the_paths_carry_the_version(document):
    """Joined, these have to be the URL a node already posts to.

    The frozen contract expressed the same address the other way round, as a
    `.../v1` server and a `/nodes/...` path, so getting this wrong would move
    every endpoint by a path segment while every part of it still looked right.
    """
    assert document["servers"] == NODE_API_SERVERS
    assert [server["url"] for server in document["servers"]] == [
        "https://api.retina.fm",
        "https://staging-api.retina.fm",
    ]
    assert all(path.startswith("/v1/nodes/") for path in document["paths"])


# ── nothing published that cannot happen ─────────────────────────────────────


def test_no_operation_publishes_a_422(document):
    """FastAPI declares one automatically wherever a request model exists, and
    under this prefix none can reach the wire: the taxonomy handler converts
    every RequestValidationError into a 400. The paired half is below."""
    published = [name for name, _ in _error_responses(document) if name.endswith(" 422")]

    assert published == []


def test_and_a_malformed_body_really_does_answer_400(node_client, registered_node):
    """The other half. Dropping the 422 from the document would be a lie if the
    server could still send one, so the two assertions travel together."""
    token, _node_id = registered_node

    response = node_client.post(
        "/v1/nodes/detection",
        json={**FRAME, "seq": -1},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 400


# ── nothing enforced that is not published ───────────────────────────────────


def test_no_bound_is_published_as_a_pydantic_keyword(document):
    """`ge` and `le` are not JSON Schema, so a consumer drops them silently.

    They appear when a constraint is applied over a type that already carries a
    validator, which is easy to reintroduce and invisible in review: the field
    still validates, and only the published bound goes missing. Walked over the
    parsed document rather than matched against the rendered file, so a leak at
    any nesting depth is caught regardless of how many spaces it happens to be
    indented under, and the failure names the schema path that carries it.
    """
    leaks = sorted(_pydantic_bound_leaks(document))

    assert leaks == [], f"pydantic bound keyword(s) reached the contract: {', '.join(leaks)}"


def test_every_numeric_bound_the_models_enforce_reaches_the_schema(document):
    schemas = document["components"]["schemas"]

    assert schemas["DetectionFrame"]["properties"]["config_version"]["minimum"] == 1
    cpu_pct = schemas["NodeHealth"]["properties"]["cpu_pct"]["anyOf"][0]
    assert (cpu_pct["minimum"], cpu_pct["maximum"]) == (0, 100)


def test_the_timestamps_are_still_typed_as_datetimes(document):
    """A custom serialiser erases `format` unless it is put back, and this is the
    one field a node uses to measure its own clock offset."""
    schemas = document["components"]["schemas"]

    for model in ("RegisterResponse", "HeartbeatResponse"):
        assert schemas[model]["properties"]["server_time"]["format"] == "date-time"


# ── the configuration schema ─────────────────────────────────────────────────
#
# Built from the validator's own tables rather than written beside them. What
# wants testing here is the document: that both operations reach one object, and
# that every field and bound the server enforces reaches it. Where those bounds
# actually sit is pinned against validate_config itself in
# tests/test_node_config_validation.py, which is the half that catches a bound
# moving.

CONFIG_REF = {"$ref": "#/components/schemas/NodeConfig"}

# The places a configuration enters the API.
CONFIG_BODIES = {
    "POST /v1/nodes/register": lambda document: document["components"]["schemas"]["RegisterRequest"]["properties"][
        "config"
    ],
    "POST /v1/nodes/link/register": lambda document: document["components"]["schemas"]["LinkRegisterRequest"][
        "properties"
    ]["config"],
    "PUT /v1/nodes/config": lambda document: document["paths"]["/v1/nodes/config"]["put"]["requestBody"]["content"][
        "application/json"
    ]["schema"],
}


def _published_config(document):
    return document["components"]["schemas"]["NodeConfig"]


def test_both_operations_reach_one_configuration_component(document):
    """It is the same object on the wire, so a client that generated two
    incompatible types from it has been told something untrue.

    Neither operation can emit this `$ref` itself, so the generator makes it.
    That is exactly the sort of substitution that fails by doing nothing, which
    is what this catches: both bodies are the reference and nothing else.
    """
    for name, body in CONFIG_BODIES.items():
        assert body(document) == CONFIG_REF, name

    assert _published_config(document)["title"] == "NodeConfig"


def test_every_field_the_validator_accepts_is_published_and_only_the_fifteen_are_required(document):
    schema = _published_config(document)

    assert set(schema["properties"]) == _REQUIRED | set(HARDWARE_FIELDS)
    assert set(schema["required"]) == _REQUIRED
    assert len(schema["required"]) == 15 and set(HARDWARE_FIELDS).isdisjoint(schema["required"])
    # The validator names an unknown key back to the caller rather than ignoring
    # it, so a document permitting one would describe a different server.
    assert schema["additionalProperties"] is False


def test_every_bound_the_validator_enforces_reaches_the_schema(document):
    """Inclusive bounds as `minimum`/`maximum` and exclusive ones as their
    `exclusive*` counterparts. A client checks a value against these before
    sending, so an inclusivity published the wrong way round rejects a config
    the server accepts. The hardware's sit on lna_state's integer and on each
    element of gain_reduction_db, and every one the document publishes is in
    the table, so none is enforced from a literal of its own."""
    properties = _published_config(document)["properties"]

    for field, (low, high, low_inclusive, high_inclusive) in _NUMERIC_BOUNDS.items():
        numeric = numeric_branch(properties[field])

        assert numeric["minimum" if low_inclusive else "exclusiveMinimum"] == low, field
        if math.isinf(high):
            # The two tolerances have no ceiling, which JSON Schema says by
            # omission. A published `.inf` would state a limit that is not
            # there and that no client could act on.
            assert "maximum" not in numeric and "exclusiveMaximum" not in numeric, field
        else:
            assert numeric["maximum" if high_inclusive else "exclusiveMaximum"] == high, field

    bounded = {
        field for field in HARDWARE_FIELDS if numeric_branch(properties[field]).get("type") in ("number", "integer")
    }
    assert bounded <= set(_NUMERIC_BOUNDS)


def test_the_nullable_fields_publish_a_null_branch(document):
    """The six coordinates, so a node whose owner cannot supply the geometry
    still registers, the two beam fields, which no node has characterised, and
    the callsign, which an owner who cannot name the illuminator leaves null,
    and the hardware, which a node that does not know it leaves null.
    A client generated from a document that omitted these cannot express the
    config the fleet actually sends."""
    properties = _published_config(document)["properties"]
    nullable = {field for field, published in properties.items() if {"type": "null"} in published.get("anyOf", [])}

    assert nullable == _NULLABLE | _NULLABLE_BEAM | _NULLABLE_CALLSIGN | set(HARDWARE_FIELDS)


def test_the_contact_operation_reaches_its_own_component(document):
    """Hoisted like the configuration, though only one operation carries it: a
    body published inline leaves the generated type named by whichever generator
    a client uses, where a component names it here."""
    from services.node_contact import contact_json_schema

    operation = document["paths"]["/v1/nodes/contact"]["put"]
    body = operation["requestBody"]["content"]["application/json"]["schema"]

    assert body == {"$ref": "#/components/schemas/NodeContact"}
    published = document["components"]["schemas"]["NodeContact"]
    assert published == contact_json_schema()
    assert published["title"] == "NodeContact"


def test_every_node_operation_publishes_its_body_as_a_component(document):
    """A generated client gets one named type per wire object, whichever
    operation carries it. An inline body is how that stops being true without
    anything failing.

    An operation with no request body has no inline body to publish. Three of
    them take none: the two reads, and the resend, which is an ask rather than
    a document."""
    for path, methods in document["paths"].items():
        for method, operation in methods.items():
            if "requestBody" not in operation:
                continue
            body = operation["requestBody"]["content"]["application/json"]["schema"]
            assert "$ref" in body, f"{method.upper()} {path} publishes its body inline"


# ── the credential ───────────────────────────────────────────────────────────


def test_the_bearer_scheme_is_published(document):
    """Without it a generated client sends no credential at all, and the four
    authenticated endpoints look open."""
    assert document["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"


def test_every_endpoint_but_registration_requires_the_bearer(document):
    requires = {(path, method) for path, method, operation in _operations(document) if operation.get("security")}

    assert requires == set(OPERATION_IDS) - UNAUTHENTICATED


# ── behaviour the schema cannot carry on its own ─────────────────────────────


def test_every_refusal_is_annotated_with_what_the_node_may_do(document):
    """The point of the `x-` vocabulary: a client acts on a field rather than on
    someone's reading of a paragraph, so a response without one is a response a
    node has to guess at."""
    for name, response in _error_responses(document):
        assert response.get("x-retry") in X_RETRY_VALUES, name
        assert isinstance(response.get("x-terminal"), bool), name


def test_only_a_refused_credential_is_terminal(document):
    """`x-terminal` means an operator has to act, and a node that keeps retrying
    is making things worse. If anything else acquires it, the vocabulary in the
    application description needs rewriting rather than this test relaxing.

    A desktop's token used on another computer is refused as one, on every
    operation that takes a token."""
    terminal = {name for name, response in _error_responses(document) if response["x-terminal"]}

    assert terminal == {
        "PUT /v1/nodes/config 401",
        "PUT /v1/nodes/contact 401",
        "PUT /v1/nodes/claim 401",
        "GET /v1/nodes/claim 401",
        "POST /v1/nodes/claim/resend 401",
        "POST /v1/nodes/detection 401",
        "POST /v1/nodes/heartbeat 401",
    } | {f"{method.upper()} {path} 403" for path, method in set(OPERATION_IDS) - UNAUTHENTICATED}


def test_only_the_operations_that_cost_a_mailbox_or_the_pipeline_are_rate_limited(document):
    """A declared 429 an operation cannot emit is a refusal a node writes a
    handler for and never sees. The claim GET reads three rows and is polled
    every few seconds by design, so it does not carry one. Linking a computer
    takes no token, so anybody at all can call it."""
    limited = {f"{method.upper()} {path}" for path, method, op in _operations(document) if "429" in op["responses"]}

    assert limited == {
        "POST /v1/nodes/detection",
        "POST /v1/nodes/heartbeat",
        "PUT /v1/nodes/config",
        "PUT /v1/nodes/claim",
        "POST /v1/nodes/claim/resend",
        "POST /v1/nodes/link",
        "POST /v1/nodes/link/poll",
        "POST /v1/nodes/link/register",
    }


def test_every_retry_after_response_publishes_the_header(document):
    """A node told to honour `Retry-After` needs the header to be part of the
    contract rather than something it discovers."""
    for name, response in _error_responses(document):
        if response["x-retry"] == "retry-after":
            assert response["headers"]["Retry-After"]["required"] is True, name


# The one refusal under this prefix that does not wear `Error`, on the two
# operations that can raise it. A constant rather than a loosened assertion, so
# that nothing else joins it without someone deciding to put it here.
#
# A node that has acquired an owner cannot correct either request, only
# reconcile with it, so what it needs is the address that won rather than the
# name of a field it got wrong. `ClaimResponse` carries that; `Error` cannot.
_NOT_AN_ERROR_BODY = {
    "PUT /v1/nodes/claim 409": "#/components/schemas/ClaimResponse",
    "POST /v1/nodes/claim/resend 409": "#/components/schemas/ClaimResponse",
}


def test_every_refusal_carries_the_contracts_error_shape(document):
    for name, response in _error_responses(document):
        schema = response["content"]["application/json"]["schema"]
        expected = _NOT_AN_ERROR_BODY.get(name, "#/components/schemas/ErrorBody")
        assert schema == {"$ref": expected}, name


def test_the_operation_ids_are_the_ones_the_node_client_was_built_against(document):
    published = {(path, method): operation["operationId"] for path, method, operation in _operations(document)}

    assert published == OPERATION_IDS


# ── the document itself ──────────────────────────────────────────────────────


def test_the_committed_file_parses_as_yaml_and_matches_the_document(document):
    assert yaml.safe_load(CONTRACT_PATH.read_text()) == document


# Substrings that mark a description as written for whoever changes this
# module rather than for a node author: internal symbols a handler's own
# docstring names, and internal reasoning a model's own docstring names when
# neither supplies an explicit `description=`. Real leaks caught here, not a
# hypothetical list: the first four are handler docstrings that used to reach
# operations before they got explicit descriptions, and the last two are
# ErrorBody's docstring before it was trimmed to what a node author needs.
_MAINTAINER_LEAKS = (
    "state.connected_nodes",
    "_file_frame",
    "services/node_config.py",
    "uvicorn",
    "exclude_none",
    "call site",
)


def test_the_descriptions_are_written_for_a_node_author(document):
    """Neither an operation's `description` nor a component schema's may carry
    prose written for whoever changes this module rather than for whoever
    implements a node against it.

    FastAPI falls an operation back to its handler's docstring, and Pydantic
    falls a schema back to its model's docstring, whenever neither supplies an
    explicit description. Both fallbacks are written for a maintainer, so this
    pins that neither leaked through into what gets published.
    """
    for path, method, operation in _operations(document):
        description = operation["description"]
        for leak in _MAINTAINER_LEAKS:
            assert leak not in description, f"{method.upper()} {path} publishes {leak}"

    for name, schema in document["components"]["schemas"].items():
        description = schema.get("description", "")
        for leak in _MAINTAINER_LEAKS:
            assert leak not in description, f"schema {name} publishes {leak}"
