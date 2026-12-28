"""The data-access gate in front of the archive reads (routes/archive.py and the map's three archive routers).

Driven through main.app as deployed: the anonymous-admin bypass off, an
administrator a verified Access identity, an account its cookie or its key.
The file reads and the listing are stubbed, and the map's requests carry a
window the route refuses before any store is read, as
tests/test_archive_rate_limit.py's do, so an admitted request answers 422 or
the stub and touches no disk.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

import routes.archive as archive_route
from core import data_access, users
from core.api_access import NodeActivityDay
from core.users import async_session_maker
from main import app
from routes.openapi_documents import keyed_operations
from scripts.generate_openapi import data_contract_document
from services import api_keys, archive_rate_limit, entitlements
from services.archive_rate_limit import ArchiveRateLimiter
from tests.ownership_helpers import own_registered_node
from tests.test_admin_users import AS_ADMIN, _Access, _sign_in
from tests.test_data_access import _account, _key, two_a_minute  # noqa: F401  (a fixture)

ADA, BOB = "ada@example.com", "bob@example.com"
NODE = "ret0a1b2c3d"
RADAR_KEY = "a-radar-key"
FLEET_REFUSAL = "Only fleet=real is served to an account; the synthetic fleet is internal."

# Each archive operation, with a request it answers without reading a store,
# and what it answers once the gate has admitted the caller.
READS = {
    "/api/data/archive": ("/api/data/archive", 200),
    "/api/data/archive/{key}": ("/api/data/archive/2026/09/01/node_ref=ref-a/part-000000-1.parquet", 200),
    "/api/data/tracks": ("/api/data/tracks?from=2000&to=1000&bbox=0,0,1,1", 422),
    "/api/data/tracks/availability": ("/api/data/tracks/availability?from=2026-09-02&to=2026-09-01", 422),
    "/api/data/detections": ("/api/data/detections?from=2000&to=1000&bbox=0,0,1,1", 422),
    "/api/data/adsb": ("/api/data/adsb?from=2000&to=1000&bbox=0,0,1,1", 422),
}
# The four that take a fleet: the map's reads.
MAP_READS = [name for name in READS if name not in ("/api/data/archive", "/api/data/archive/{key}")]
TRACKS = READS["/api/data/tracks"][0]

each_read = pytest.mark.parametrize(("path", "admitted"), READS.values(), ids=READS.keys())


@pytest.fixture(autouse=True)
def _as_deployed(monkeypatch):
    monkeypatch.setattr(users, "AUTH_BYPASS", False)
    monkeypatch.setattr(users, "access_identity", _Access())
    monkeypatch.setenv("RADAR_API_KEY", RADAR_KEY)


@pytest.fixture(autouse=True)
def _archive_store(monkeypatch):
    """The Data Explorer's listing and file read answer from nothing."""
    monkeypatch.setattr(archive_route, "public_scope", lambda: None)
    monkeypatch.setattr(archive_route, "list_files", AsyncMock(return_value={"files": [], "count": 0, "total": 0}))
    monkeypatch.setattr(archive_route, "read_file", lambda scope, key, reader: {"key": key})


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _contributor(email: str) -> users.User:
    """An account whose node reported on each of the last 20 complete days, which the contributor rule entitles."""

    async def _make() -> users.User:
        now = datetime.now(UTC)
        user = await users.get_or_create_magic_link_user(email)
        await own_registered_node(NODE, str(user.id), since=now - timedelta(days=40))
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(NodeActivityDay))
            db.add_all(NodeActivityDay(node_id=NODE, day=date.today() - timedelta(days=k)) for k in range(1, 21))
        assert await entitlements.evaluate_contributors(now) == {str(user.id)}
        return user

    return asyncio.run(_make())


def _reason(response) -> tuple[int, str]:
    return response.status_code, response.json()["detail"]["reason"]


@each_read
def test_a_caller_with_no_credentials_is_refused(client, path, admitted):
    refused = client.get(path)
    assert _reason(refused) == (401, "missing_credentials")
    assert refused.headers["www-authenticate"] == "Bearer"


@each_read
def test_a_signed_in_account_that_contributes_nothing_is_refused_with_why(client, path, admitted):
    refused = client.get(path, headers=_sign_in(_account(BOB, entitled=False)))
    assert _reason(refused) == (403, "not_entitled")


@each_read
def test_a_signed_in_contributor_reads_it_by_session_and_by_key(client, path, admitted):
    ada = _contributor(ADA)
    _, key = _key(ada)
    assert client.get(path, headers=_sign_in(ada)).status_code == admitted
    assert client.get(path, headers={"x-apikey": key}).status_code == admitted


@each_read
def test_a_granted_account_an_administrator_and_the_radar_key_read_it(client, path, admitted):
    assert client.get(path, headers=_sign_in(_account(ADA))).status_code == admitted
    assert client.get(path, headers=AS_ADMIN).status_code == admitted
    assert client.get(path, headers={"X-API-Key": RADAR_KEY}).status_code == admitted


@each_read
def test_a_revoked_key_and_a_wrong_radar_key_are_refused(client, path, admitted):
    key_id, key = _key(_account(ADA))
    asyncio.run(api_keys.revoke_key(key_id))
    assert _reason(client.get(path, headers={"x-apikey": key})) == (401, "invalid_key")
    assert _reason(client.get(path, headers={"X-API-Key": "not-the-radar-key"})) == (401, "invalid_key")


def test_a_contributor_whose_access_lapses_is_refused_from_then_on(client, monkeypatch):
    ada = _contributor(ADA)
    cookie = _sign_in(ada)
    assert client.get(TRACKS, headers=cookie).status_code == 422

    async def _go_quiet() -> None:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(NodeActivityDay))
        await entitlements.evaluate_contributors(datetime.now(UTC))

    # No grace, so the job's next run lapses a contributor that stopped reporting.
    monkeypatch.setenv("CONTRIBUTOR_GRACE_DAYS", "0")
    asyncio.run(_go_quiet())
    assert _reason(client.get(TRACKS, headers=cookie)) == (403, "lapsed")


@pytest.mark.parametrize("name", MAP_READS)
@pytest.mark.parametrize("fleet", ["synthetic", "all"])
def test_the_synthetic_fleet_is_for_internal_access_alone(client, name, fleet):
    path = f"{READS[name][0]}&fleet={fleet}"
    ada = _account(ADA)
    _, key = _key(ada)

    for headers in (_sign_in(ada), {"x-apikey": key}):
        refused = client.get(path, headers=headers)
        assert (refused.status_code, refused.json()) == (403, {"detail": FLEET_REFUSAL})
    assert client.get(path, headers={"X-API-Key": RADAR_KEY}).status_code == 422
    assert client.get(path, headers=AS_ADMIN).status_code == 422
    assert client.get(f"{READS[name][0]}&fleet=real", headers={"x-apikey": key}).status_code == 422


def test_an_archive_read_spends_one_request_of_the_tiers_minute(client, monkeypatch, two_a_minute):  # noqa: F811
    """The gate is named on the router and on its include, and still counts a request once."""
    monkeypatch.setattr(data_access, "_clock", lambda: 1000.0)
    _, key = _key(_account(ADA))

    answers = [client.get(path, headers={"x-apikey": key}) for path in (TRACKS, "/api/data/archive", TRACKS)]

    assert [answer.status_code for answer in answers[:2]] == [422, 200]
    assert _reason(answers[2]) == (429, "rate_limited")
    assert answers[2].headers["retry-after"] == "20"


def test_a_caller_the_gate_refuses_spends_none_of_its_addresss_archive_budget(client, monkeypatch):
    """So only callers the gate admits can fill the limiter's map of addresses."""
    monkeypatch.setenv("ARCHIVE_RATE_BURST", "1")
    monkeypatch.setenv("ARCHIVE_RATE_PER_MINUTE", "0")
    monkeypatch.setattr(archive_rate_limit, "_limiter", ArchiveRateLimiter.from_environment(clock=lambda: 1000.0))
    _, key = _key(_account(ADA))

    assert [client.get(TRACKS).status_code for _ in range(3)] == [401, 401, 401]
    assert client.get(TRACKS, headers={"x-apikey": key}).status_code == 422
    refused = client.get(TRACKS, headers={"x-apikey": key})
    assert (refused.status_code, refused.json()) == (
        429,
        {"detail": "Too many archive requests from this address; try again in 10 s."},
    )


def test_the_archive_reads_are_in_the_keyed_contract():
    assert {(path, "get") for path in READS} <= keyed_operations(app.routes)
    assert set(READS) <= set(data_contract_document()["paths"])
