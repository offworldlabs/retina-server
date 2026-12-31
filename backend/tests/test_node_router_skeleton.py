"""Router wiring and per-path body caps for the v1 node API.

These tests assert on the middleware and the router wiring rather than on any
response payload: see the `!= 413` note below before changing an assertion.
"""

import pytest
from fastapi.testclient import TestClient

import main
from routes.nodes import NODE_BODY_LIMITS
from tests.route_helpers import served_endpoints

# The lifespan starts background workers this file has no use for, so the client
# is built without the context-manager form that would run it.
client = TestClient(main.app, raise_server_exceptions=False)

# The method each path answers to, from the wire contract: config and contact
# are PUTs, the rest are POSTs. Sending the wrong verb would still exercise the
# middleware, but it would stop doing so the moment a handler landed.
NODE_METHODS = {
    "/v1/nodes/register": "POST",
    "/v1/nodes/config": "PUT",
    "/v1/nodes/heartbeat": "POST",
    "/v1/nodes/detection": "POST",
    "/v1/nodes/contact": "PUT",
    "/v1/nodes/claim": "PUT",
    # The one path here whose operation takes no body. It is capped all the
    # same, so the cap tests exercise it like any other.
    "/v1/nodes/claim/resend": "POST",
    "/v1/nodes/link": "POST",
    "/v1/nodes/link/poll": "POST",
    "/v1/nodes/link/register": "POST",
}

KIB = 1024


def _send_to(path: str, method: str, body: bytes):
    return client.request(method, path, content=body, headers={"Content-Type": "application/json"})


def _send(path: str, body: bytes):
    return _send_to(path, NODE_METHODS[path], body)


@pytest.mark.parametrize("path", sorted(NODE_METHODS))
def test_one_byte_over_the_cap_is_refused(path):
    """A body over the path's own cap gets 413 in the node error taxonomy."""
    r = _send(path, b"x" * (NODE_BODY_LIMITS[path] + 1))
    assert r.status_code == 413
    assert r.json() == {"error": "too_large"}


@pytest.mark.parametrize("path", sorted(NODE_METHODS))
def test_a_body_at_the_cap_is_not_refused(path):
    """The largest permitted body passes the cap.

    Asserted as `!= 413` rather than a status: the point of the test is that the
    middleware let the request through, whatever the handler then answers, so
    leave the assertion alone rather than tightening it to the code you now see.
    """
    r = _send(path, b"x" * NODE_BODY_LIMITS[path])
    assert r.status_code != 413


@pytest.mark.parametrize("path", sorted(NODE_METHODS))
def test_a_trailing_slash_does_not_escape_the_cap(path):
    """`/v1/nodes/register/` is capped the same as `/v1/nodes/register`.

    The middleware runs ahead of routing, so it never sees the path Starlette
    would canonicalise. Matching the raw path alone let a caller opt out of an
    8 KiB cap into the 5 MB global one by adding a character.
    """
    r = _send_to(f"{path}/", NODE_METHODS[path], b"x" * (NODE_BODY_LIMITS[path] + 1))
    assert r.status_code == 413
    assert r.json() == {"error": "too_large"}


@pytest.mark.parametrize(
    ("path", "body", "field"),
    [
        ("/v1/nodes/register", rb'{"config": {"tx_callsign": "\ud800"}}', "config.tx_callsign"),
        ("/v1/nodes/config", rb'{"sdr_model": "\ud800"}', "sdr_model"),
        ("/v1/nodes/contact", rb'{"first_name": "A\udfff"}', "first_name"),
        ("/v1/nodes/claim", rb'{"email": "\ud800@example.com"}', "email"),
        ("/v1/nodes/heartbeat", rb'{"errors": ["fine", "\ud800"]}', "errors.1"),
        # The bytes UTF-8 would have for it, which json.loads takes too.
        ("/v1/nodes/detection", b'{"tracker": {"run": "\xed\xa0\x80"}}', "tracker.run"),
        # A key, which is named as it was escaped.
        ("/v1/nodes/config", rb'{"\ud800": 1}', r"\ud800"),
    ],
)
def test_text_that_cannot_be_stored_is_a_400_naming_its_field(path, body, field):
    """On every path that takes text, and before anybody is looked up: no token
    is sent here, and no database is behind the client."""
    r = _send(path, body)
    assert (r.status_code, r.json()) == (400, {"error": "invalid_body", "detail": field})


def test_every_capped_path_has_a_method_and_vice_versa():
    """Guards against a new endpoint landing in one table but not the other.

    `NODE_METHODS` drives the parametrised cap tests above; `NODE_BODY_LIMITS`
    drives the middleware. A path in only one would either go untested here or
    make `_send` raise a `KeyError` no test surfaces.
    """
    assert set(NODE_METHODS) == set(NODE_BODY_LIMITS)


def test_detection_cap_is_larger_than_the_other_three():
    """The 64 KiB detection cap is real, not a copy-paste of 8 KiB.

    Same `!= 413` reasoning as above.
    """
    assert NODE_BODY_LIMITS["/v1/nodes/detection"] == 64 * KIB
    assert set(NODE_BODY_LIMITS.values()) == {KIB, 2 * KIB, 8 * KIB, 64 * KIB}
    r = _send("/v1/nodes/detection", b"x" * (8 * KIB + 1))
    assert r.status_code != 413


def test_a_non_node_path_is_not_capped_at_8_kib():
    """The per-path table governs only the paths in it.

    Same `!= 413` reasoning as above.
    """
    r = client.post(
        "/api/radar/detections",
        content=b"x" * (8 * KIB + 1),
        headers={"Content-Type": "application/json", "X-API-Key": "test-key-abc123"},
    )
    assert r.status_code != 413


def test_a_non_node_path_over_the_global_cap_keeps_the_detail_shape():
    """The two refusal shapes stay distinct.

    Node paths answer the taxonomy's `{"error": ...}`; everything else keeps the
    pre-existing `{"detail": ...}`. Folding the two branches into one would
    change a shape callers already parse, so this test pins them apart.
    """
    r = client.post(
        "/api/radar/detections",
        content=b"x" * 100,  # small body, oversized declaration
        headers={
            "Content-Length": str(10 * 1024 * 1024),
            "Content-Type": "application/json",
            "X-API-Key": "test-key-abc123",
        },
    )
    assert r.status_code == 413
    body = r.json()
    assert "error" not in body
    assert str(main._MAX_BODY_BYTES) in body["detail"]


def test_the_node_router_is_mounted_under_v1_nodes():
    """The prefix is right and main mounts that exact router object.

    The prefix and the identity confirm that main imported the object it mounts,
    not that the mount call ran. The routes the app serves confirm that: every
    path in NODE_METHODS must be served under its method. Since FastAPI 0.137.0
    `app.routes` holds an internal node per included router rather than a copy
    of its routes, so they are read through tests/route_helpers.py.
    """
    from routes import nodes

    assert nodes.router.prefix == "/v1/nodes"
    assert main.nodes_router is nodes.router
    served = {(path, method) for path, methods in served_endpoints(main.app) for method in methods}
    assert set(NODE_METHODS.items()) <= served


def test_the_skeleton_carries_all_three_endpoint_modules():
    """Each endpoint module is wired into the parent router.

    The includes are what the skeleton exists for, and while every router is
    still empty they leave no evidence behind: dropping all three would not
    fail a single assertion above. Identity against each module's own router
    is the available guard, and it catches the realistic regression of a
    module being renamed or its import dropped. It does not prove
    `include_router` ran; test_the_node_router_is_mounted_under_v1_nodes does.
    """
    from routes import node_config, node_register, node_stream, nodes

    assert nodes.node_register_router is node_register.router
    assert nodes.node_config_router is node_config.router
    assert nodes.node_stream_router is node_stream.router


def test_main_wires_the_node_caps_into_the_middleware():
    """The cap table reaches the middleware rather than sitting unused."""
    limits = [m.kwargs.get("limits") for m in main.app.user_middleware if m.cls is main.LimitUploadSize]
    assert limits == [NODE_BODY_LIMITS]
