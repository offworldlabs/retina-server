"""POST /v1/nodes/register.

Three things are asserted here that are requirements rather than preferences,
and each has a test whose name says so: the rate limiter runs before the Mender
call, configuration validation runs after identity resolution, and every refusal
class answers with one body and one jittered Retry-After.

The re-registration tests stand in for the reflash path: a board that comes back
with the same node_id keeps its node_ref and its configuration version, and its
previous token dies. There is no heartbeat handler on this branch to spend the
dead token against, so the revocation is asserted through `bearer_node`, which
is the predicate every authenticated endpoint resolves through anyway.
"""

import base64
import hashlib
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool
from starlette.requests import Request

import main
from core import state
from core.mender_mirror import SYNC_STATE_ID, MenderDevice, MenderSyncState
from core.nodes import Node, NodeClaim, NodeConfig, NodeReregisterHold, NodeToken
from core.users import User
from routes import node_register
from services import alerting, mender, node_auth, node_rate_limits, owner_nodes, publication, reregistration
from services.node_claim_store import set_owner
from services.node_rate_limits import REGISTRATION_LIMITS, RegistrationRateLimiter, registration_limiter
from tests.claim_mail_helpers import HOST_APP, Outbox, configure_mail

NODE_ID = "ret1a2b3c4d"
UNKNOWN_ID = "retdeadbeef"
PENDING_ID = "ret0badcafe"
UNREACHABLE_ID = "retc0ffee00"
OTHER_ID = "ret000000ff"

# The fifteen fields `NodeConfig` requires, at contract 1.1.1. Same geometry as
# conftest's `_NODE_CONFIG_VALUES`, restated rather than imported: these are the
# values a node puts on the wire, and the fixture's are the columns a seeded row
# carries, so a test that swapped one for the other would stop noticing if the
# handler dropped a field between them.
VALID_CONFIG = {
    "rx_lat": 51.42,
    "rx_lon": -0.91,
    "rx_alt_ft": 120.0,
    "tx_lat": 51.37,
    "tx_lon": -0.88,
    "tx_alt_ft": 900.0,
    # Free text with spaces, per the contract: not a regulatory callsign.
    "tx_callsign": "Crystal Palace",
    "fc_hz": 570_000_000.0,
    "fs_hz": 2_000_000.0,
    "beam_width_deg": 41.0,
    # Null rather than absent: broadside, not aimed due north.
    "beam_azimuth_deg": None,
    "max_range_km": 50.0,
    "cpi_s": 0.5,
    "delay_tolerance_us": 6.67,
    "doppler_tolerance_hz": 5.0,
}

AGREEMENTS = {
    "licence": {"version": "2026-07-01", "accepted_at": "2026-07-31T09:12:00Z"},
    "remote_management": {"version": "2026-07-01", "accepted_at": "2026-07-31T09:12:00Z"},
    "publication": {"version": "2026-07-01", "accepted_at": "2026-07-31T09:12:00Z", "choice": "public"},
}

HOURLY_LIMIT = REGISTRATION_LIMITS[0][0]


def _body(node_id: str = NODE_ID, **overrides) -> dict:
    body = {
        "node_id": node_id,
        "board_model": "raspberrypi5-4gb",
        "agreements": AGREEMENTS,
        "config": dict(VALID_CONFIG),
    }
    return body | overrides


def _register(client, node_id: str = NODE_ID, **overrides):
    return client.post("/v1/nodes/register", json=_body(node_id, **overrides))


def _bearer_request(token: str) -> Request:
    """The minimum scope `bearer_node` reads, as in tests/test_node_fixtures.py."""
    return Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})


def _committed(session, sql: str) -> list[tuple]:
    """Read the fixture database through a connection of its own.

    Everything else here asserts through `node_session`, which is the session the
    handler wrote on, so a flush looks exactly like a commit: the writes are
    visible either way. A second connection sees only what has been committed,
    which is the difference the transaction contract is about. A handler that
    flushed rather than committed would hand a node a token that the request's
    session rolls back on close, and the node would 401 forever afterwards
    holding a credential the server never stored.
    """
    # closing() as well as the connection's own context manager: that one ends
    # the transaction and leaves the handle open.
    with closing(sqlite3.connect(session.get_bind().url.database)) as connection:
        return connection.execute(sql).fetchall()


async def _resolves(session, token: str) -> bool:
    try:
        await node_auth.bearer_node(_bearer_request(token), session)
    except HTTPException as exc:
        assert exc.status_code == 401
        return False
    return True


@pytest.fixture(autouse=True)
def _isolate_process_state():
    """The registration limiter's counters outlive a test.

    It is a module-level singleton rather than per-request state, so a
    registration in one test would otherwise spend another's allowance.
    """
    registration_limiter.reset()
    yield
    registration_limiter.reset()


@pytest.fixture(autouse=True)
def _no_ambient_mender_source(monkeypatch):
    """Every test here starts on the API, whatever the shell exported: lookup_device
    reads MENDER_SOURCE per call, so an ambient value would switch the whole file."""
    monkeypatch.delenv("MENDER_SOURCE", raising=False)
    monkeypatch.delenv("MENDER_MIRROR_MAX_AGE_S", raising=False)


@pytest.fixture
def no_quiet_window(monkeypatch):
    """REREGISTER_QUIET_S=0, so a node with no verified owner registers again at
    once: for the tests of what registering again does rather than when it may."""
    monkeypatch.setenv("REREGISTER_QUIET_S", "0")


# ── The happy path ───────────────────────────────────────────────────────────


def test_an_accepted_device_registers(node_client, accepted_in_mender):
    accepted_in_mender(NODE_ID)

    response = _register(node_client)

    assert response.status_code == 200
    payload = response.json()
    assert 32 <= len(payload["token"]) <= 128
    assert payload["node_ref"].startswith("nde") and len(payload["node_ref"]) == 15
    assert payload["config_version"] == 1
    # RFC 3339 UTC with a Z, which is the form the node parses to measure its
    # clock offset.
    assert payload["server_time"].endswith("Z")


async def test_the_registered_node_is_active_and_holds_a_live_token(node_client, accepted_in_mender, node_session):
    accepted_in_mender(NODE_ID)

    token = _register(node_client).json()["token"]

    node = await node_session.get(Node, NODE_ID)
    assert node.status == "active"
    assert node.board_model == "raspberrypi5-4gb"
    assert node.active_config_version == 1
    assert await _resolves(node_session, token)


async def test_the_configuration_is_stored_as_version_one(node_client, accepted_in_mender, node_session):
    accepted_in_mender(NODE_ID)

    _register(node_client)

    rows = (await node_session.execute(select(NodeConfig).where(NodeConfig.node_id == NODE_ID))).scalars().all()
    assert len(rows) == 1
    assert rows[0].version == 1
    assert rows[0].superseded_at is None
    assert rows[0].rx_lat == pytest.approx(51.42)
    assert rows[0].cpi_s == pytest.approx(0.5)
    # Null survives the round trip: 0.0 would aim an unaimed node due north.
    assert rows[0].beam_azimuth_deg is None


async def test_the_hardware_a_node_reports_is_stored_with_its_configuration(
    node_client, accepted_in_mender, node_session
):
    """Each of the two pairs arrives as one field and is stored as two columns."""
    accepted_in_mender(NODE_ID)
    hardware = {
        "sdr_model": "SDR-A1",
        "gain_reduction_db": [10.0, 20.0],
        "lna_state": 3,
        "antenna_model": "Yagi-8",
        "antenna_gain_dbi": 11.5,
        "antenna_polarisation": "horizontal",
        "feedline_loss_db": 1.5,
        "local_adsb_receiver": True,
        "notch_filters": [True, False],
    }

    response = _register(node_client, config=VALID_CONFIG | hardware)

    assert response.status_code == 200
    node_session.expire_all()
    row = (await node_session.execute(select(NodeConfig).where(NodeConfig.node_id == NODE_ID))).scalar_one()
    assert (row.sdr_model, row.lna_state, row.antenna_model) == ("SDR-A1", 3, "Yagi-8")
    assert (row.antenna_gain_dbi, row.antenna_polarisation, row.feedline_loss_db) == (11.5, "horizontal", 1.5)
    assert (row.gain_reduction_ref_db, row.gain_reduction_surv_db) == (10.0, 20.0)
    assert row.local_adsb_receiver is True
    assert row.notch_dab is True
    assert row.notch_rf is False


def test_the_registration_is_committed_rather_than_left_pending(node_client, accepted_in_mender, node_session):
    """The five writes are one transaction, and it is this handler that ends it."""
    accepted_in_mender(NODE_ID)

    _register(node_client)

    assert _committed(node_session, "SELECT node_id FROM nodes") == [(NODE_ID,)]
    assert _committed(node_session, "SELECT count(*) FROM node_tokens WHERE revoked_at IS NULL") == [(1,)]
    assert _committed(node_session, "SELECT version FROM node_configs") == [(1,)]


async def test_the_agreement_records_are_stored(node_client, accepted_in_mender, node_session):
    """What the owner accepted is the record the licence rests on, so it is
    asserted field by field rather than as a spot check."""
    accepted_in_mender(NODE_ID)

    _register(node_client)

    node = await node_session.get(Node, NODE_ID)
    assert node.licence_version == "2026-07-01"
    assert node.licence_accepted_at is not None
    assert node.remote_management_version == "2026-07-01"
    assert node.remote_management_accepted_at is not None
    assert node.publication == "public"
    assert node.publication_version == "2026-07-01"
    assert node.publication_chosen_at is not None


async def test_an_acceptance_sent_with_an_offset_is_stored_as_the_instant(
    node_client, accepted_in_mender, node_session
):
    """SQLite stores no offset, so an aware value is written as its own wall
    clock and read back as the UTC everything else in these tables is. A licence
    accepted at 09:12+02:00 filed as 09:12 UTC is two hours late, and can end up
    appearing to postdate the registration it authorised."""
    accepted_in_mender(NODE_ID)
    offset = {"version": "2026-07-01", "accepted_at": "2026-07-31T09:12:00+02:00"}

    _register(node_client, agreements=AGREEMENTS | {"licence": offset})

    node = await node_session.get(Node, NODE_ID)
    assert node.licence_accepted_at == datetime(2026, 7, 31, 7, 12, tzinfo=UTC)


async def test_a_private_choice_is_recorded_as_private(node_client, accepted_in_mender, node_session):
    accepted_in_mender(NODE_ID)
    agreements = AGREEMENTS | {"publication": AGREEMENTS["publication"] | {"choice": "private"}}

    _register(node_client, agreements=agreements)

    node = await node_session.get(Node, NODE_ID)
    assert node.publication == "private"


def test_agreements_missing_publication_is_rejected(node_client, accepted_in_mender):
    """A refusal from the model, not a server-side default.

    The ADR's "a registration with no recorded choice resolves to public" is
    about a node with no stored choice, not about a body that omits the field,
    which `Agreements` declares required.
    """
    accepted_in_mender(NODE_ID)
    agreements = {k: v for k, v in AGREEMENTS.items() if k != "publication"}

    response = _register(node_client, agreements=agreements)

    assert response.status_code == 400
    assert response.json() == {"error": "invalid_body", "detail": "agreements.publication"}


async def test_the_node_reaches_the_pipeline(node_client, accepted_in_mender, node_session):
    """Without this the node is registered and invisible: nothing else puts a
    node into `connected_nodes` between deploys."""
    accepted_in_mender(NODE_ID)

    _register(node_client)

    entry = state.connected_nodes[NODE_ID]
    assert entry["status"] == "active"
    assert entry["config"]["rx_lat"] == pytest.approx(51.42)
    assert state.node_associator.node_geometries[NODE_ID].rx_lat == pytest.approx(51.42)


# ── Refusals ─────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("no_quiet_window")
def test_every_refusal_class_shares_one_body(
    node_client, accepted_in_mender, unknown_in_mender, pending_in_mender, mender_down
):
    """Unknown, not yet accepted, unreachable and rate limited are one answer.

    Byte-identical bodies rather than equal JSON: a difference in key order or
    whitespace is as much of an oracle as a difference in wording.
    """
    unknown_in_mender(UNKNOWN_ID)
    unknown = _register(node_client, UNKNOWN_ID)
    pending_in_mender(PENDING_ID)
    pending = _register(node_client, PENDING_ID)
    mender_down()
    unreachable = _register(node_client, UNREACHABLE_ID)

    accepted_in_mender(NODE_ID)
    for _ in range(HOURLY_LIMIT):
        assert _register(node_client).status_code == 200
    limited = _register(node_client)

    refusals = [unknown, pending, unreachable, limited]
    assert {r.status_code for r in refusals} == {403}
    assert len({r.content for r in refusals}) == 1
    assert all(int(r.headers["retry-after"]) > 0 for r in refusals)


def test_a_colliding_registration_is_refused_rather_than_a_500(
    node_client, accepted_in_mender, node_session, monkeypatch
):
    """Two registrations for one node_id can interleave at the Mender lookup,
    which is an await on a network call: both read no row, both insert, and the
    loser hits the primary key. The node then sees a defined refusal it already
    knows how to back off from, rather than a 500, and its retry finds the row
    the winner committed.

    Driven by making the write raise rather than by racing two requests: the
    fixture client is synchronous, and what wants asserting is the handler's
    answer to the collision rather than the scheduler's ability to produce one.
    """
    accepted_in_mender(NODE_ID)

    async def _collide(*_args, **_kwargs):
        raise IntegrityError("INSERT INTO nodes", {}, Exception("UNIQUE constraint failed: nodes.node_id"))

    monkeypatch.setattr(node_register, "upsert_config", _collide)

    response = _register(node_client)

    assert response.status_code == 403
    assert response.json() == {"error": "forbidden"}
    assert int(response.headers["retry-after"]) > 0
    # Rolled back, so the winner's row is the only one that can exist.
    assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]


async def test_a_refused_registration_writes_nothing(node_client, unknown_in_mender, node_session):
    unknown_in_mender(UNKNOWN_ID)

    _register(node_client, UNKNOWN_ID)

    assert await node_session.get(Node, UNKNOWN_ID) is None
    assert (await node_session.execute(select(NodeToken))).scalars().all() == []


def test_mender_unreachable_raises_the_alert(node_client, mender_down, alerts):
    """The one alert distinguishing "could not ask" from "does not know". They
    are the same 403 on the wire, but only one means the whole fleet is stuck."""
    mender_down()

    assert _register(node_client, UNREACHABLE_ID).status_code == 403
    assert [a[0] for a in alerts] == ["mender_unreachable"]


def test_the_unreachable_alert_carries_the_reason(node_client, mender_down, alerts):
    """What tells an operator Mender being down from a stale mirror or a typo."""
    mender_down()

    _register(node_client, UNREACHABLE_ID)

    assert alerts == [
        ("mender_unreachable", f"registration for {UNREACHABLE_ID} could not reach Mender: no route", None)
    ]


def test_an_unknown_device_raises_no_alert(node_client, unknown_in_mender, alerts):
    """Mender answering "no" is the ordinary case during bring-up. Alerting on
    it would bury the unreachable alert that matters."""
    unknown_in_mender(UNKNOWN_ID)

    assert _register(node_client, UNKNOWN_ID).status_code == 403
    assert alerts == []


# ── Signed registrations ─────────────────────────────────────────────────────


def _public_pem(key) -> str:
    return key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()


def _signed(key, body: bytes, node_id: str = NODE_ID, offset_s: int = 0) -> list[tuple[str, str]]:
    """The two headers of a registration signed `offset_s` from now, with the
    text spelled out as the contract gives it rather than taken from the server."""
    timestamp = str(int(time.time()) + offset_s)
    text = f"retina-node-registration-v1\n{node_id}\n{timestamp}\n{hashlib.sha256(body).hexdigest()}".encode()
    if isinstance(key, rsa.RSAPrivateKey):
        signature = key.sign(text, padding.PKCS1v15(), hashes.SHA256())
    elif isinstance(key, ec.EllipticCurvePrivateKey):
        signature = key.sign(text, ec.ECDSA(hashes.SHA256()))
    else:
        signature = key.sign(text)
    encoded = base64.b64encode(signature).decode()
    return [("Retina-Node-Timestamp", timestamp), ("Retina-Node-Signature", f"v1={encoded}")]


def _send(client, body: bytes, headers: list[tuple[str, str]]) -> httpx.Response:
    headers = [("Content-Type", "application/json"), *headers]
    return client.post("/v1/nodes/register", content=body, headers=headers)


def _register_signed(client, key) -> httpx.Response:
    body = json.dumps(_body()).encode()
    return _send(client, body, _signed(key, body))


def _fingerprint(key) -> str:
    return hashlib.sha256(key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).hexdigest()


def test_a_registration_signed_with_any_supported_key_is_accepted_and_the_key_recorded(
    node_client, accepted_in_mender, node_session
):
    """Over the bytes sent, which here are laid out as no serialiser of the
    server's own would write them."""
    keys = {
        "ret1a2b3c4d": ed25519.Ed25519PrivateKey.generate(),
        "ret9f8e7d6c": rsa.generate_private_key(65537, 2048),
        "ret2b3c4d5e": ec.generate_private_key(ec.SECP256R1()),
    }
    for node_id, key in keys.items():
        accepted_in_mender(node_id, _public_pem(key))
        body = json.dumps(_body(node_id), indent=3, sort_keys=True).encode()

        assert _send(node_client, body, _signed(key, body, node_id)).status_code == 200, type(key)

    recorded = dict(_committed(node_session, "SELECT node_id, proved_key_fingerprint FROM nodes"))
    assert recorded == {node_id: _fingerprint(key) for node_id, key in keys.items()}


def test_a_signature_that_does_not_verify_is_refused_and_registers_nothing(
    node_client, accepted_in_mender, node_session, alerts
):
    key = ed25519.Ed25519PrivateKey.generate()
    accepted_in_mender(NODE_ID, _public_pem(key))
    body = json.dumps(_body()).encode()
    timestamp, signature = _signed(key, body)
    name, value = signature
    # Refused before the configuration is looked at, which would answer 400.
    invalid = json.dumps(_body(config={})).encode()
    cases = {
        "another key": (invalid, _signed(ed25519.Ed25519PrivateKey.generate(), invalid)),
        "body changed after signing": (body + b" ", [timestamp, signature]),
        "no timestamp": (body, [signature]),
        "no signature": (body, [timestamp]),
        "repeated header": (body, [timestamp, signature, signature]),
        "malformed base64": (body, [timestamp, (name, value + "*")]),
        "unknown version": (body, [timestamp, (name, value.replace("v1=", "v2=", 1))]),
    }
    for case, (sent, headers) in cases.items():
        registration_limiter.reset()
        response = _send(node_client, sent, headers)
        assert (response.status_code, response.json()) == (403, {"error": "forbidden"}), case

    assert _committed(node_session, "SELECT node_id FROM nodes") == []
    assert alerts == []


def test_a_signature_is_good_within_ten_minutes_of_the_servers_clock(node_client, accepted_in_mender):
    key = ed25519.Ed25519PrivateKey.generate()
    accepted_in_mender(NODE_ID, _public_pem(key))
    body = json.dumps(_body()).encode()

    # A few seconds of room on the side the test's own running time eats into.
    for offset_s, status in ((-601, 403), (610, 403), (-590, 200)):
        assert _send(node_client, body, _signed(key, body, offset_s=offset_s)).status_code == status, offset_s


def test_with_signatures_required_an_unsigned_new_node_is_refused_and_leaves_nothing(
    node_client, accepted_in_mender, node_session, alerts, monkeypatch, caplog
):
    monkeypatch.setenv("NODE_REGISTER_PROOF_REQUIRED", "True")
    accepted_in_mender(NODE_ID)

    # Refused before the configuration is looked at, which would answer 400.
    response = _register(node_client, config={})

    assert (response.status_code, response.json()) == (403, {"error": "forbidden"})
    assert _committed(node_session, "SELECT node_id FROM nodes") == []
    assert alerts == []
    logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "routes.node_register"]
    assert logged == [("WARNING", f"registration of {NODE_ID} refused: not signed, and a signature is required")]


# ── The two orderings ────────────────────────────────────────────────────────


def test_an_invalid_config_is_a_400_only_after_identity_resolves(node_client, accepted_in_mender, unknown_in_mender):
    """A 400 reachable before identity resolution would turn the difference
    between 400 and 403 into an oracle for which identities exist."""
    accepted_in_mender(NODE_ID)

    bad = _register(node_client, config=dict(VALID_CONFIG, rx_lat=999))

    assert bad.status_code == 400
    # `detail` is the field name rather than a sentence: retina-gui puts the
    # message next to the input, and this end does not own its wording.
    assert bad.json() == {"error": "invalid_config", "detail": "rx_lat"}

    unknown_in_mender(UNKNOWN_ID)
    both_wrong = _register(node_client, UNKNOWN_ID, config=dict(VALID_CONFIG, rx_lat=999))
    assert both_wrong.status_code == 403


def test_an_over_long_unknown_config_key_is_still_a_400(node_client, accepted_in_mender):
    """The rejected field is named back to the caller, and an unknown key is
    whatever JSON the caller sent. A key longer than the contract's bound on
    `detail` is well inside the 8 KiB body cap, so it has to be truncated rather
    than trusted to fit: unbounded, it fails the response model's own validation
    and turns this 400 into a 500 on an unauthenticated endpoint."""
    accepted_in_mender(NODE_ID)

    response = _register(node_client, config=dict(VALID_CONFIG, **{"x" * 513: 1}))

    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "invalid_config"
    assert body["detail"] == "x" * 512


@pytest.mark.usefixtures("no_quiet_window")
def test_the_rate_limiter_fires_before_the_mender_call(node_client, accepted_in_mender, mender_down, alerts):
    """D26. An unauthenticated caller must not be able to drive traffic at the
    Mender tenant by looping on registration.

    Mender is taken down once the allowance is spent, so a handler that asked it
    anyway would raise `mender_unreachable` and fail here rather than silently
    answering the same 403 either way.
    """
    accepted_in_mender(NODE_ID)
    for _ in range(HOURLY_LIMIT):
        assert _register(node_client).status_code == 200

    mender_down()
    limited = _register(node_client)

    assert limited.status_code == 403
    # Not `alerts == []`: the four re-registrations above each raise a hold.
    assert "mender_unreachable" not in [a[0] for a in alerts]


@pytest.mark.usefixtures("no_quiet_window")
def test_the_limiter_is_keyed_per_node_id(node_client, accepted_in_mender):
    """One board in a retry loop must not lock the rest of the fleet out."""
    accepted_in_mender(NODE_ID)
    for _ in range(HOURLY_LIMIT):
        assert _register(node_client).status_code == 200
    assert _register(node_client).status_code == 403

    accepted_in_mender(OTHER_ID)
    assert _register(node_client, OTHER_ID).status_code == 200


@pytest.mark.usefixtures("no_quiet_window")
def test_one_network_uses_its_own_share_of_the_node_ids_and_no_more(node_client, accepted_in_mender, monkeypatch):
    """A share of two node_ids, in a map with room for three."""
    monkeypatch.setattr(node_rate_limits, "REGISTRATION_NETWORK_LIMIT", (2, 86400))
    monkeypatch.setattr(node_register, "registration_limiter", RegistrationRateLimiter(max_tracked=6))

    def register(address: str, node_id: str):
        accepted_in_mender(node_id)
        return _register(TestClient(main.app, client=(address, 5000)), node_id)

    # Three addresses of one IPv6 /48. A node_id it has used is not counted again.
    assert register("2001:db8:1:1::1", "ret1a2b3c4d").status_code == 200
    assert register("2001:db8:1:2::1", "ret1a2b3c4d").status_code == 200
    assert register("2001:db8:1:2::1", "ret2b3c4d5e").status_code == 200
    refused = register("2001:db8:1:3::1", "ret3a4b5c6d")
    assert (refused.status_code, refused.json()) == (403, {"error": "forbidden"})
    assert register("2001:db8:1:3::1", "ret1a2b3c4d").status_code == 200

    assert register("203.0.113.1", "ret3a4b5c6d").status_code == 200


def test_a_malformed_node_id_never_reaches_mender(node_client, mender_down, alerts):
    """`lookup_device` matches on `identity_data["node_id"]`, which Mender's
    records default to the empty string, so an empty identity would resolve to
    whichever device carries none. The model's pattern is what stops it, so a
    body that fails it must be refused before the lookup rather than by it."""
    mender_down()

    assert node_client.post("/v1/nodes/register", json=_body() | {"node_id": ""}).status_code == 400
    assert node_client.post("/v1/nodes/register", json=_body() | {"node_id": "retZZZZZZZZ"}).status_code == 400
    assert alerts == []


# ── Re-registration, the reflash path ────────────────────────────────────────


@pytest.mark.usefixtures("no_quiet_window")
async def test_re_registration_revokes_the_previous_token(node_client, accepted_in_mender, node_session, alerts):
    accepted_in_mender(NODE_ID)
    first = _register(node_client).json()["token"]

    second = _register(node_client).json()["token"]

    assert second != first
    assert not await _resolves(node_session, first)
    assert await _resolves(node_session, second)
    revoked = (
        (await node_session.execute(select(NodeToken).where(NodeToken.token_hash == node_auth.token_hash(first))))
        .scalars()
        .one()
    )
    assert revoked.revoked_reason == "reflash"
    # Registering again is on the record, however it was allowed.
    assert [a[0] for a in alerts] == ["registration_held"]


@pytest.mark.usefixtures("no_quiet_window")
async def test_re_registration_clears_the_previous_owners_contact(
    node_client, accepted_in_mender, node_session, alerts
):
    """A reflash can be a board changing hands, and the contact row would
    otherwise go on naming the previous owner as the person to call."""
    accepted_in_mender(NODE_ID)
    token = _register(node_client).json()["token"]
    node_client.put(
        "/v1/nodes/contact",
        json={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com", "phone": None},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert _committed(node_session, "SELECT count(*) FROM node_contacts") == [(1,)]

    _register(node_client)

    assert _committed(node_session, "SELECT count(*) FROM node_contacts") == [(0,)]


@pytest.mark.usefixtures("no_quiet_window")
def test_the_hold_alert_fires_after_the_commit(node_client, accepted_in_mender, node_session, monkeypatch):
    """A rolled back registration must not alert about a revocation that did not
    happen, so the alert is asserted on what was committed when it fired rather
    than on the order of two lines.

    Patched here rather than through the `alerts` fixture, which captures the
    call but not the state at the moment of it.
    """
    committed_at_alert = []

    def _capture(alert_type: str, _message: str, _meta: dict | None = None) -> None:
        revoked = _committed(node_session, "SELECT count(*) FROM node_tokens WHERE revoked_reason = 'reflash'")
        committed_at_alert.append((alert_type, revoked[0][0]))

    monkeypatch.setattr(alerting, "send_alert", _capture)
    accepted_in_mender(NODE_ID)
    _register(node_client)

    _register(node_client)

    assert committed_at_alert == [("registration_held", 1)]


def test_a_first_registration_raises_no_hold(node_client, accepted_in_mender, alerts):
    accepted_in_mender(NODE_ID)

    _register(node_client)

    assert alerts == []


@pytest.mark.usefixtures("no_quiet_window")
def test_re_registration_keeps_the_node_ref_and_returns_the_held_version(node_client, accepted_in_mender):
    """A board told its version is 1 when the server holds 2 gets a 409 on every
    frame afterwards, forever."""
    accepted_in_mender(NODE_ID)
    first = _register(node_client).json()
    moved = _register(node_client, config=dict(VALID_CONFIG, max_range_km=60.0)).json()

    again = _register(node_client, config=dict(VALID_CONFIG, max_range_km=60.0)).json()

    assert moved["config_version"] == 2
    assert again["config_version"] == 2
    assert first["node_ref"] == moved["node_ref"] == again["node_ref"]


@pytest.mark.usefixtures("no_quiet_window")
async def test_a_blocked_board_re_registers_without_returning_to_the_pipeline(
    node_client, accepted_in_mender, node_session
):
    """A reflash must not be the way to undo an operator's block.

    The block is honoured by the detection handler, which reads node.status, and
    by the pipeline entry, which is what puts a node on the map. Registration
    writes the second of those, so it has to respect the first.
    """
    accepted_in_mender(NODE_ID)
    _register(node_client)
    node = await node_session.get(Node, NODE_ID)
    node.status = "blocked"
    await node_session.commit()
    with state.connected_nodes_lock:
        state.connected_nodes.pop(NODE_ID, None)

    assert _register(node_client).status_code == 200

    assert NODE_ID not in state.connected_nodes
    assert (await node_session.get(Node, NODE_ID)).status == "blocked"


@pytest.mark.usefixtures("no_quiet_window")
async def test_re_registration_records_a_withdrawn_publication_choice(node_client, accepted_in_mender, node_session):
    """Nobody chose on the website, so a board that comes back with a changed
    choice is not left carrying the old one."""
    accepted_in_mender(NODE_ID)
    _register(node_client)
    agreements = AGREEMENTS | {"publication": AGREEMENTS["publication"] | {"choice": "private"}}

    _register(node_client, agreements=agreements)

    node = await node_session.get(Node, NODE_ID)
    assert node.publication == "private"


def _choose_on_the_website(session, monkeypatch, owner: str, private: bool):
    monkeypatch.setattr(owner_nodes, "async_session_maker", async_sessionmaker(session.bind))
    return owner_nodes.edit(NODE_ID, owner, private=private)


async def test_a_choice_made_on_the_website_stands_when_the_node_registers_again(
    node_client, accepted_in_mender, node_session, monkeypatch
):
    """Hidden, then shown, by the owner; the other two records are the node's."""
    accepted_in_mender(NODE_ID)
    _register(node_client)
    owner = await _give_verified_owner(node_session)
    again = {name: record | {"version": "2026-12-01"} for name, record in AGREEMENTS.items()}
    for private, choice in ((True, "private"), (False, "public")):
        await _choose_on_the_website(node_session, monkeypatch, owner, private)
        [chosen] = _committed(node_session, "SELECT publication, publication_version, publication_chosen_at FROM nodes")
        assert chosen[:2] == (choice, None)
        await _allow_as_admin(node_session)

        assert _register(node_client, agreements=again).status_code == 200

        stored = "SELECT publication, publication_version, publication_chosen_at, licence_version FROM nodes"
        assert _committed(node_session, stored) == [(*chosen, "2026-12-01")]


@pytest.mark.parametrize("new_owner", [None, "0b7e9d2c-1a3f-4e6d-9c8b-7a6f5e4d3c2b"], ids=["released", "reassigned"])
@pytest.mark.parametrize("private,sent", [(True, "public"), (False, "private")], ids=["hidden", "shown"])
@pytest.mark.usefixtures("no_quiet_window")
async def test_a_change_of_owner_keeps_a_node_hidden_and_ends_a_choice_to_show_it(
    node_client, accepted_in_mender, node_session, monkeypatch, private, sent, new_owner
):
    accepted_in_mender(NODE_ID)
    agreements = AGREEMENTS | {"publication": AGREEMENTS["publication"] | {"choice": sent}}
    _register(node_client, agreements=agreements)
    owner = await _give_verified_owner(node_session)
    await _choose_on_the_website(node_session, monkeypatch, owner, private)

    await set_owner(node_session, NODE_ID, new_owner)
    await node_session.commit()

    assert _register(node_client, agreements=agreements).status_code == 200
    assert _committed(node_session, "SELECT publication FROM nodes") == [("private",)]


# ── Who may register again ───────────────────────────────────────────────────

HELD = f"{NODE_ID} asked to register again; held until its owner or an administrator allows it"


async def _give_verified_owner(session) -> str:
    """Give NODE_ID an owner who confirmed the claim, committed, and return their account id."""
    owner = User(email="owner@example.com")
    session.add(owner)
    await session.flush()
    session.add(NodeClaim(node_id=NODE_ID, user_id=str(owner.id), email=owner.email, verified=True))
    await session.commit()
    return str(owner.id)


async def test_a_live_node_with_a_verified_owner_is_held_and_its_owner_mailed_once(
    node_client, accepted_in_mender, unknown_in_mender, node_session, alerts, monkeypatch, tmp_path
):
    """Nothing of the node's moves, the refusal is every refusal's, and two
    attempts mail the owner once, with the node's page and nothing of the caller."""
    configure_mail(monkeypatch, tmp_path)
    outbox = Outbox(monkeypatch, node_session)
    accepted_in_mender(NODE_ID)
    first = _register(node_client).json()
    contact = {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com", "phone": None}
    node_client.put("/v1/nodes/contact", json=contact, headers={"Authorization": f"Bearer {first['token']}"})
    await _give_verified_owner(node_session)
    private = AGREEMENTS | {"publication": AGREEMENTS["publication"] | {"choice": "private"}}

    held = [_register(node_client, agreements=private, config=dict(VALID_CONFIG, max_range_km=60.0)) for _ in range(2)]
    unknown_in_mender(UNKNOWN_ID)
    unknown = _register(node_client, UNKNOWN_ID)

    assert [r.status_code for r in held] == [403, 403]
    assert {r.content for r in held} == {unknown.content}
    assert await _resolves(node_session, first["token"])
    assert _committed(node_session, "SELECT publication, active_config_version FROM nodes") == [("public", 1)]
    assert _committed(node_session, "SELECT count(*) FROM node_configs") == [(1,)]
    assert _committed(node_session, "SELECT count(*) FROM node_contacts") == [(1,)]
    assert alerts == [("registration_held", HELD, None)] * 2
    [mailed] = await outbox.send()
    assert mailed.to == "owner@example.com"
    assert f"https://{HOST_APP}/nodes/{first['node_ref']}" in mailed.text
    assert "testclient" not in mailed.text + mailed.html


async def test_a_node_with_no_verified_owner_registers_again_once_silent(
    node_client, accepted_in_mender, node_session, alerts, monkeypatch
):
    monkeypatch.setenv("REREGISTER_QUIET_S", "3600")
    accepted_in_mender(NODE_ID)
    _register(node_client)
    two_hours_ago = datetime.now(UTC) - timedelta(hours=2)
    node_session.add(Node(node_id=OTHER_ID, node_ref=node_auth.mint_node_ref(), last_seen_at=two_hours_ago))
    await node_session.commit()

    heard = _register(node_client)
    accepted_in_mender(OTHER_ID)
    silent = _register(node_client, OTHER_ID)

    assert (heard.status_code, silent.status_code) == (403, 200)
    assert [a[1] for a in alerts] == [HELD, f"{OTHER_ID} re-registered (quiet); previous token revoked"]


def test_an_out_of_range_quiet_setting_falls_back_to_its_default(node_client, accepted_in_mender, monkeypatch):
    monkeypatch.setenv("REREGISTER_QUIET_S", "99999999999")
    accepted_in_mender(NODE_ID)
    _register(node_client)

    assert _register(node_client).status_code == 403


async def test_an_approval_lets_one_registration_through(node_client, accepted_in_mender, node_session, alerts):
    accepted_in_mender(NODE_ID)
    first = _register(node_client).json()["token"]
    owner = await _give_verified_owner(node_session)
    await reregistration.allow(
        node_session, NODE_ID, role="owner", user_id=owner, by="owner@example.com", now=datetime.now(UTC)
    )
    await node_session.commit()

    allowed = _register(node_client)
    again = _register(node_client)

    assert (allowed.status_code, again.status_code) == (200, 403)
    assert not await _resolves(node_session, first)
    assert await _resolves(node_session, allowed.json()["token"])
    assert [a[1] for a in alerts] == [f"{NODE_ID} re-registered (approval by owner); previous token revoked", HELD]


async def test_an_expired_approval_lets_nothing_through(node_client, accepted_in_mender, node_session):
    accepted_in_mender(NODE_ID)
    token = _register(node_client).json()["token"]
    await _give_verified_owner(node_session)
    two_days_ago = datetime.now(UTC) - timedelta(days=2)
    await reregistration.allow(
        node_session, NODE_ID, role="admin", user_id=None, by="admin@example.com", now=two_days_ago
    )
    await node_session.commit()

    assert _register(node_client).status_code == 403
    assert await _resolves(node_session, token)


async def test_a_node_that_has_proved_a_key_is_refused_unsigned_and_nobody_is_mailed(
    node_client, accepted_in_mender, node_session, alerts, monkeypatch, tmp_path
):
    """An approval could not admit such an attempt, so its owner is not asked for one."""
    configure_mail(monkeypatch, tmp_path)
    outbox = Outbox(monkeypatch, node_session)
    key = ed25519.Ed25519PrivateKey.generate()
    accepted_in_mender(NODE_ID, _public_pem(key))
    assert _register_signed(node_client, key).status_code == 200
    await _give_verified_owner(node_session)

    # Refused before the configuration is looked at, which would answer 400.
    response = _register(node_client, config={})

    assert (response.status_code, response.json()) == (403, {"error": "forbidden"})
    assert alerts == [("registration_held", f"{NODE_ID} asked to register again without proving its key; held", None)]
    assert _committed(node_session, "SELECT last_held_at IS NULL FROM node_reregister_holds") == [(0,)]
    assert await outbox.rows() == []


async def _allow_as_admin(session) -> None:
    await reregistration.allow(
        session, NODE_ID, role="admin", user_id=None, by="admin@example.com", now=datetime.now(UTC)
    )
    await session.commit()


async def test_an_approval_given_after_a_signed_attempt_admits_only_its_key(
    node_client, accepted_in_mender, node_session, monkeypatch
):
    """Nor does silence admit another while that approval is open."""
    key, other = ed25519.Ed25519PrivateKey.generate(), ed25519.Ed25519PrivateKey.generate()
    accepted_in_mender(NODE_ID, _public_pem(key))
    token = _register(node_client).json()["token"]
    assert _register_signed(node_client, key).status_code == 403
    await _allow_as_admin(node_session)
    monkeypatch.setenv("REREGISTER_QUIET_S", "0")

    unsigned = _register(node_client)
    accepted_in_mender(NODE_ID, _public_pem(other))
    another = _register_signed(node_client, other)

    assert (unsigned.status_code, another.status_code) == (403, 403)
    assert await _resolves(node_session, token)
    assert _committed(node_session, "SELECT used_at, cancelled_at FROM node_reregister_approvals") == [(None, None)]
    accepted_in_mender(NODE_ID, _public_pem(key))
    assert _register_signed(node_client, key).status_code == 200
    assert _committed(node_session, "SELECT proved_key_fingerprint FROM nodes") == [(_fingerprint(key),)]


async def test_an_unsigned_attempt_does_not_replace_a_held_signed_one(node_client, accepted_in_mender, node_session):
    key = ed25519.Ed25519PrivateKey.generate()
    accepted_in_mender(NODE_ID, _public_pem(key))
    _register(node_client)
    held = [_register_signed(node_client, key).status_code, _register(node_client).status_code]
    await _allow_as_admin(node_session)

    unsigned = _register(node_client)
    signed = _register_signed(node_client, key)

    assert held == [403, 403]
    assert (unsigned.status_code, signed.status_code) == (403, 200)


async def test_an_unsigned_attempt_replaces_a_held_one_whose_key_is_no_longer_accepted(
    node_client, accepted_in_mender, node_session
):
    key, since = ed25519.Ed25519PrivateKey.generate(), ed25519.Ed25519PrivateKey.generate()
    accepted_in_mender(NODE_ID, _public_pem(key))
    _register(node_client)
    signed = _register_signed(node_client, key)
    accepted_in_mender(NODE_ID, _public_pem(since))

    unsigned = _register(node_client)
    await _allow_as_admin(node_session)

    assert (signed.status_code, unsigned.status_code) == (403, 403)
    assert _register(node_client).status_code == 200


async def test_a_proved_key_with_no_held_attempt_beside_it_counts_for_nothing(
    node_client, accepted_in_mender, node_session
):
    """An earlier release clears the attempt's time and leaves its key."""
    key = ed25519.Ed25519PrivateKey.generate()
    leftover = update(NodeReregisterHold).values(last_held_at=None, proved_key_fingerprint=_fingerprint(key))
    accepted_in_mender(NODE_ID, _public_pem(key))
    _register(node_client)
    _register(node_client)
    await node_session.execute(leftover)
    await node_session.commit()

    assert _register(node_client).status_code == 403
    held = "SELECT last_held_at IS NOT NULL, proved_key_fingerprint FROM node_reregister_holds"
    assert _committed(node_session, held) == [(1, None)]

    await node_session.execute(leftover)
    await _allow_as_admin(node_session)
    assert _register(node_client).status_code == 200


class TestRegistrationPublicationCache:
    @pytest.fixture(autouse=True)
    def _policy_uses_registration_database(self, node_session, monkeypatch):
        engine = create_engine(f"sqlite:///{node_session.get_bind().url.database}", poolclass=NullPool)
        publication._reset_for_tests()
        monkeypatch.setattr(publication, "_sync_engine", lambda: engine)
        yield
        publication._reset_for_tests()
        engine.dispose()

    @staticmethod
    def _agreements(choice):
        return AGREEMENTS | {"publication": AGREEMENTS["publication"] | {"choice": choice}}

    def test_new_private_registration_refreshes_policy_before_pipeline_publication(
        self, node_client, accepted_in_mender, monkeypatch
    ):
        accepted_in_mender(NODE_ID)
        assert publication.private_node_ids() == frozenset()
        observed = []
        register = node_register.register_with_pipeline

        async def inspect_policy(session, node):
            observed.append(publication.is_private(node.node_id))
            await register(session, node)

        monkeypatch.setattr(node_register, "register_with_pipeline", inspect_policy)
        response = _register(node_client, agreements=self._agreements("private"))
        assert response.status_code == 200
        assert observed == [True]
        assert publication.is_private(NODE_ID)

    @pytest.mark.parametrize("old,new", [("public", "private"), ("private", "public")])
    @pytest.mark.parametrize("status", ["active", "blocked"])
    @pytest.mark.usefixtures("no_quiet_window")
    async def test_reregistration_refreshes_changed_choice(
        self, node_client, accepted_in_mender, node_session, monkeypatch, old, new, status
    ):
        accepted_in_mender(NODE_ID)
        assert _register(node_client, agreements=self._agreements(old)).status_code == 200
        assert publication.is_private(NODE_ID) is (old == "private")
        node = await node_session.get(Node, NODE_ID)
        node.status = status
        await node_session.commit()
        register = AsyncMock()
        monkeypatch.setattr(node_register, "register_with_pipeline", register)

        assert _register(node_client, agreements=self._agreements(new)).status_code == 200
        assert publication.is_private(NODE_ID) is (new == "private")
        assert register.await_count == (1 if status == "active" else 0)
        assert (await node_session.get(Node, NODE_ID)).status == status

    @pytest.mark.parametrize("integrity", [False, True])
    def test_failed_commit_does_not_invalidate_or_publish(
        self, node_client, accepted_in_mender, node_session, monkeypatch, integrity
    ):
        accepted_in_mender(NODE_ID)
        assert publication.private_node_ids() == frozenset()
        invalidate = Mock(wraps=publication.invalidate)
        register = AsyncMock()
        error = (
            IntegrityError("COMMIT", {}, RuntimeError("commit failed")) if integrity else RuntimeError("commit failed")
        )
        monkeypatch.setattr(publication, "invalidate", invalidate)
        monkeypatch.setattr(node_session, "commit", AsyncMock(side_effect=error))
        monkeypatch.setattr(node_register, "register_with_pipeline", register)

        response = _register(node_client, agreements=self._agreements("private"))
        assert response.status_code == (403 if integrity else 500)
        invalidate.assert_not_called()
        register.assert_not_awaited()
        assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]

    def test_pipeline_failure_keeps_committed_privacy_effective(
        self, node_client, accepted_in_mender, node_session, monkeypatch
    ):
        accepted_in_mender(NODE_ID)
        assert publication.private_node_ids() == frozenset()
        monkeypatch.setattr(
            node_register, "register_with_pipeline", AsyncMock(side_effect=RuntimeError("pipeline failed"))
        )

        response = _register(node_client, agreements=self._agreements("private"))
        assert response.status_code == 500
        assert _committed(node_session, "SELECT publication FROM nodes") == [("private",)]
        assert publication.is_private(NODE_ID)


# ── MENDER_SOURCE ────────────────────────────────────────────────────────────
#
# The mirror is seeded straight into node_session's migrated database, so these
# do not depend on the snapshot route.

# conftest's accepted_in_mender key, so a mirror row built from it agrees with
# what that fixture serves.
MENDER_PUBKEY = "-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n"
# The mirror's clock, frozen: ages are rounded up, so on a real clock a
# snapshot seeded 1000 s old reads as 1001 s once the request is slow.
NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)
SHARED = "node_id shared by 2 devices"


@pytest.fixture(autouse=True)
def _frozen_mirror_clock(monkeypatch):
    monkeypatch.setattr(mender, "_now", lambda: NOW)


def _mender_must_not_be_asked(monkeypatch) -> list[httpx.Request]:
    """Record every request to Mender, answered 500 so one cannot pass for an answer."""
    calls: list[httpx.Request] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, json={"error": "the mirror read asked Mender"})

    monkeypatch.setattr(mender, "_transport", httpx.MockTransport(_handler))
    return calls


def _mirror_row(
    node_id: str = NODE_ID,
    auth_status: str = "accepted",
    *,
    present: bool = True,
    mender_device_id: str | None = None,
    snapshot_issue: str | None = None,
) -> MenderDevice:
    """The device accepted_in_mender describes, as the snapshot route would store it."""
    accepted = auth_status == "accepted"
    return MenderDevice(
        mender_device_id=mender_device_id or ("b7e2" if node_id == NODE_ID else f"dev-{node_id}"),
        node_id=node_id,
        auth_status=auth_status,
        auth_set_id="as-1" if accepted else None,
        auth_set_pubkey=MENDER_PUBKEY if accepted else None,
        auth_set_fingerprint=mender._fingerprint(MENDER_PUBKEY) if accepted else None,
        last_confirmed_at=NOW,
        present=present,
        snapshot_issue=snapshot_issue,
    )


async def _seed_mirror(session, *devices: MenderDevice, age_s: float | None = 0.0) -> None:
    """Mirror rows and a sync state whose last snapshot is age_s old at NOW,
    committed; negative is ahead of NOW. age_s=None leaves the state out: no
    snapshot has ever arrived."""
    session.add_all(devices)
    if age_s is not None:
        received = NOW - timedelta(seconds=age_s)
        session.add(
            MenderSyncState(
                id=SYNC_STATE_ID,
                last_snapshot_at=received,
                generated_at=received - timedelta(seconds=1),
                device_count=len(devices),
                source="mender-auto-accept@test",
            )
        )
    await session.commit()


async def _age_snapshot(session, age_s: float) -> None:
    await session.execute(update(MenderSyncState).values(last_snapshot_at=NOW - timedelta(seconds=age_s)))
    await session.commit()


def _unreachable(node_id: str, reason: str) -> tuple[str, str, None]:
    return ("mender_unreachable", f"registration for {node_id} could not reach Mender: {reason}", None)


class TestMirrorSource:
    """MENDER_SOURCE=mirror: answered from mender_devices, with no Mender call
    and no MENDER_PAT. Every test here fails if Mender is asked."""

    @pytest.fixture(autouse=True)
    def _mirror(self, monkeypatch):
        monkeypatch.setenv("MENDER_SOURCE", "mirror")
        monkeypatch.delenv("MENDER_PAT", raising=False)
        calls = _mender_must_not_be_asked(monkeypatch)
        yield
        assert calls == [], "mirror mode asked Mender"

    async def test_an_accepted_device_registers(self, node_client, node_session, alerts, monkeypatch):
        calls = _mender_must_not_be_asked(monkeypatch)
        await _seed_mirror(node_session, _mirror_row())

        response = _register(node_client)

        assert response.status_code == 200
        assert _committed(node_session, "SELECT node_id FROM nodes") == [(NODE_ID,)]
        assert alerts == []
        assert calls == []

    @pytest.mark.parametrize("auth_status", ["pending", "rejected", "ambiguous"])
    async def test_a_device_not_accepted_is_refused_without_an_alert(
        self, node_client, node_session, alerts, auth_status
    ):
        await _seed_mirror(node_session, _mirror_row(auth_status=auth_status))

        assert _register(node_client).status_code == 403
        assert alerts == []
        assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]

    async def test_an_unknown_device_is_refused_without_an_alert(self, node_client, node_session, alerts):
        await _seed_mirror(node_session, _mirror_row(OTHER_ID))

        assert _register(node_client).status_code == 403
        assert alerts == []

    async def test_a_device_gone_from_the_fleet_is_refused(self, node_client, node_session, alerts):
        """Decommissioned in Mender: kept with present false, and refused."""
        await _seed_mirror(node_session, _mirror_row(present=False))

        assert _register(node_client).status_code == 403
        assert alerts == []
        assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]

    # A device the snapshot kept with an issue refuses its node_id alone, as
    # ambiguous: no mender_unreachable, which says the whole fleet is blocked.

    async def test_an_entry_with_an_issue_is_refused_without_an_alert(self, node_client, node_session, alerts):
        """Accepted, with its auth set, and still refused: the issue is what decides."""
        await _seed_mirror(node_session, _mirror_row(snapshot_issue="auth_set_pubkey too long"))

        assert _register(node_client).status_code == 403
        assert alerts == []
        assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]

    async def test_two_flagged_devices_sharing_the_node_id_are_refused_without_an_alert(
        self, node_client, node_session, alerts
    ):
        await _seed_mirror(
            node_session,
            _mirror_row(snapshot_issue=SHARED),
            _mirror_row(mender_device_id="c9f3", snapshot_issue=SHARED),
        )

        assert _register(node_client).status_code == 403
        assert alerts == []
        assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]

    async def test_a_flagged_device_beside_a_clean_one_is_refused_without_an_alert(
        self, node_client, node_session, alerts
    ):
        """The clean device is not chosen over the flagged one."""
        await _seed_mirror(
            node_session,
            _mirror_row(),
            _mirror_row(mender_device_id="c9f3", snapshot_issue="accepted without an auth set"),
        )

        assert _register(node_client).status_code == 403
        assert alerts == []
        assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]

    async def test_a_clean_device_registers_beside_flagged_ones_for_other_node_ids(
        self, node_client, node_session, alerts
    ):
        await _seed_mirror(
            node_session,
            _mirror_row(),
            _mirror_row(OTHER_ID, snapshot_issue=SHARED),
            _mirror_row(OTHER_ID, mender_device_id="c9f3", snapshot_issue=SHARED),
        )

        assert _register(node_client).status_code == 200
        assert _register(node_client, OTHER_ID).status_code == 403
        assert _committed(node_session, "SELECT node_id FROM nodes") == [(NODE_ID,)]
        assert alerts == []

    async def test_no_snapshot_yet_is_refused_and_alerted_as_a_stale_mirror(self, node_client, node_session, alerts):
        await _seed_mirror(node_session, _mirror_row(), age_s=None)

        assert _register(node_client).status_code == 403
        assert alerts == [_unreachable(NODE_ID, "mirror stale (no snapshot yet)")]

    async def test_a_stale_snapshot_is_refused_and_alerted_with_its_age(self, node_client, node_session, alerts):
        """The auto-accept host being down: an accepted row in a stale mirror is
        not an answer."""
        await _seed_mirror(node_session, _mirror_row(), age_s=1000)

        assert _register(node_client).status_code == 403
        assert alerts == [_unreachable(NODE_ID, "mirror stale (last snapshot 1000 s ago, limit 300 s)")]

    async def test_a_snapshot_from_the_future_is_refused_and_alerted_as_stale(self, node_client, node_session, alerts):
        """This server's clock stepped back past the last push, so how long ago
        it was is no longer known, and a dead mirror could pass for fresh."""
        await _seed_mirror(node_session, _mirror_row(), age_s=-31)

        assert _register(node_client).status_code == 403
        assert alerts == [
            _unreachable(NODE_ID, "mirror stale (last snapshot is 31 s in the future, the server clock went back)")
        ]
        assert _committed(node_session, "SELECT count(*) FROM nodes") == [(0,)]

    async def test_a_snapshot_up_to_30_s_ahead_is_fresh(self, node_client, node_session, alerts):
        """Clock jitter, not a step back."""
        await _seed_mirror(node_session, _mirror_row(), age_s=-30)

        assert _register(node_client).status_code == 200
        assert alerts == []

    async def test_registration_resumes_once_a_new_snapshot_lands(self, node_client, node_session, alerts):
        await _seed_mirror(node_session, _mirror_row(), age_s=1000)
        assert _register(node_client).status_code == 403

        await _age_snapshot(node_session, 0)

        assert _register(node_client).status_code == 200
        assert [a[0] for a in alerts] == ["mender_unreachable"]

    async def test_a_malformed_max_age_is_refused_and_alerted(self, node_client, node_session, alerts, monkeypatch):
        monkeypatch.setenv("MENDER_MIRROR_MAX_AGE_S", "five minutes")
        await _seed_mirror(node_session, _mirror_row())

        assert _register(node_client).status_code == 403
        assert alerts == [
            _unreachable(NODE_ID, "mirror stale (MENDER_MIRROR_MAX_AGE_S='five minutes' is not a number)")
        ]

    async def test_every_mirror_refusal_shares_one_body(self, node_client, node_session):
        """Unknown, not accepted, flagged and stale are one answer, as they are from the API."""
        await _seed_mirror(
            node_session, _mirror_row(PENDING_ID, "pending"), _mirror_row(OTHER_ID, snapshot_issue=SHARED)
        )
        unknown = _register(node_client, UNKNOWN_ID)
        pending = _register(node_client, PENDING_ID)
        flagged = _register(node_client, OTHER_ID)
        await _age_snapshot(node_session, 1000)
        stale = _register(node_client)

        refusals = [unknown, pending, flagged, stale]
        assert {r.status_code for r in refusals} == {403}
        assert len({r.content for r in refusals}) == 1
        assert all(int(r.headers["retry-after"]) > 0 for r in refusals)

    @pytest.mark.usefixtures("no_quiet_window")
    async def test_the_rate_limiter_fires_before_the_mirror_is_read(
        self, node_client, node_session, alerts, monkeypatch
    ):
        """D26 in mirror mode. The mirror is emptied once the allowance is spent,
        so a handler that read it anyway would raise mender_unreachable as well
        as show up in the count."""
        reads: list[str] = []
        lookup_mirror = mender._lookup_mirror

        async def _counted(node_id, session):
            reads.append(node_id)
            return await lookup_mirror(node_id, session)

        monkeypatch.setattr(mender, "_lookup_mirror", _counted)
        await _seed_mirror(node_session, _mirror_row())
        for _ in range(HOURLY_LIMIT):
            assert _register(node_client).status_code == 200
        assert reads == [NODE_ID] * HOURLY_LIMIT
        await node_session.execute(delete(MenderSyncState))
        await node_session.commit()

        limited = _register(node_client)

        assert limited.status_code == 403
        assert reads == [NODE_ID] * HOURLY_LIMIT
        # Not `alerts == []`: the re-registrations above each raise a hold.
        assert "mender_unreachable" not in [a[0] for a in alerts]


class TestShadowSource:
    """MENDER_SOURCE=shadow: the API decides and alerts as in api; the mirror is
    read after it and compared only in the log."""

    @pytest.fixture(autouse=True)
    def _shadow(self, monkeypatch, caplog):
        monkeypatch.setenv("MENDER_SOURCE", "shadow")
        with caplog.at_level(logging.INFO, logger=mender.logger.name):
            yield

    @staticmethod
    def _shadow_lines(caplog) -> list[tuple[int, str]]:
        return [(r.levelno, r.getMessage()) for r in caplog.records if "mender shadow" in r.getMessage()]

    async def test_agreement_registers_and_is_logged(self, node_client, node_session, accepted_in_mender, caplog):
        accepted_in_mender(NODE_ID)
        await _seed_mirror(node_session, _mirror_row())

        assert _register(node_client).status_code == 200
        assert self._shadow_lines(caplog) == [(logging.INFO, f"mender shadow agrees for {NODE_ID}")]

    async def test_a_mirror_that_accepts_cannot_admit_what_the_api_refuses(
        self, node_client, node_session, pending_in_mender, alerts, caplog
    ):
        pending_in_mender(NODE_ID)
        await _seed_mirror(node_session, _mirror_row())

        assert _register(node_client).status_code == 403
        assert alerts == []
        [(level, line)] = self._shadow_lines(caplog)
        assert level == logging.WARNING
        assert line.startswith(f"mender shadow disagrees for {NODE_ID}: api=pending ")

    async def test_a_mirror_that_refuses_cannot_refuse_what_the_api_accepts(
        self, node_client, node_session, accepted_in_mender, caplog
    ):
        accepted_in_mender(NODE_ID)
        await _seed_mirror(node_session, _mirror_row(auth_status="pending"))

        assert _register(node_client).status_code == 200
        [(level, line)] = self._shadow_lines(caplog)
        assert level == logging.WARNING
        assert line.startswith(f"mender shadow disagrees for {NODE_ID}: api=accepted ")
        assert " mirror=pending " in line

    async def test_a_flagged_mirror_entry_is_a_disagreement_and_the_api_admits(
        self, node_client, node_session, accepted_in_mender, alerts, caplog
    ):
        """The row matches the API's answer but for its issue, which in mirror
        mode would refuse this node."""
        accepted_in_mender(NODE_ID)
        await _seed_mirror(node_session, _mirror_row(snapshot_issue=SHARED))

        assert _register(node_client).status_code == 200
        assert alerts == []
        [(level, line)] = self._shadow_lines(caplog)
        assert level == logging.WARNING
        assert line.startswith(f"mender shadow disagrees for {NODE_ID}: api=accepted device=b7e2 set=as-1 ")
        assert line.endswith(" mirror=ambiguous device=b7e2 set=None fp=None")

    async def test_a_stale_mirror_is_logged_and_registration_goes_ahead(
        self, node_client, node_session, accepted_in_mender, alerts, caplog
    ):
        accepted_in_mender(NODE_ID)
        await _seed_mirror(node_session, _mirror_row(), age_s=None)

        assert _register(node_client).status_code == 200
        assert alerts == []
        assert self._shadow_lines(caplog) == [
            (logging.WARNING, f"mender shadow could not read the mirror for {NODE_ID}: mirror stale (no snapshot yet)")
        ]

    async def test_a_failed_mirror_read_leaves_the_registration_writable(
        self, node_client, node_session, accepted_in_mender, caplog
    ):
        """The mirror is read through the request's own session, which then
        carries the registration's writes: a database error in the read must
        not cost the commit."""
        accepted_in_mender(NODE_ID)
        await node_session.execute(text("DROP TABLE mender_sync_state"))
        await node_session.commit()

        assert _register(node_client).status_code == 200
        assert _committed(node_session, "SELECT count(*) FROM node_tokens WHERE revoked_at IS NULL") == [(1,)]
        assert self._shadow_lines(caplog) == [
            (
                logging.WARNING,
                f"mender shadow could not read the mirror for {NODE_ID}: "
                "mirror unreadable: no such table: mender_sync_state",
            )
        ]

    async def test_mender_down_alerts_as_in_api(self, node_client, node_session, mender_down, alerts, caplog):
        mender_down()
        await _seed_mirror(node_session, _mirror_row(UNREACHABLE_ID))

        assert _register(node_client, UNREACHABLE_ID).status_code == 403
        assert alerts == [_unreachable(UNREACHABLE_ID, "no route")]
        assert self._shadow_lines(caplog) == []


def test_an_unknown_source_is_refused_and_alerted_without_asking_mender(node_client, alerts, monkeypatch):
    """A typo in MENDER_SOURCE fails closed rather than falling back to a mode."""
    monkeypatch.setenv("MENDER_SOURCE", "mirrror")
    calls = _mender_must_not_be_asked(monkeypatch)

    assert _register(node_client).status_code == 403
    assert alerts == [_unreachable(NODE_ID, "unknown MENDER_SOURCE 'mirrror'")]
    assert calls == []


@pytest.mark.parametrize("raw", ["", "API ", " Api\n"], ids=["empty", "upper-trailing", "mixed"])
def test_the_api_is_the_source_whatever_its_spelling(node_client, accepted_in_mender, monkeypatch, raw):
    monkeypatch.setenv("MENDER_SOURCE", raw)
    accepted_in_mender(NODE_ID)

    assert _register(node_client).status_code == 200
