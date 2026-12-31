"""A computer linking itself to its owner's account: /v1/nodes/link, the poll and
the registration, and the machine check on the token it gets.

Through the app and its own database. The owner's side of it, including who may
approve what, is tests/test_link_routes.py.
"""

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.requests import Request

from core.node_links import NodeLinkRequest
from core.nodes import Desktop, Node, NodeClaim, NodeConfig, NodeEvent, NodeToken
from core.users import User, async_session_maker, engine
from services import node_linking
from services.node_auth import bearer_node, token_hash
from services.node_rate_limits import FixedWindowCounters
from tests.claim_mail_helpers import HOST_APP
from tests.desktop_helpers import (
    CONFIG,
    MACHINE,
    OTHER_MACHINE,
    approved,
    beat,
    link,
    open_linking,
    poll,
    register,
    start,
)
from tests.owner_helpers import as_user, sign_in, user_id_of
from tests.test_desktops import _desktop

ADA, BOB = "ada@example.com", "bob@example.com"
INVALID = (403, {"error": "link_invalid"})
WRONG_MACHINE = (403, {"error": "wrong_machine"})


@pytest.fixture
def app(monkeypatch):
    import main

    open_linking(monkeypatch)
    client = TestClient(main.app, raise_server_exceptions=False)
    yield client
    client.close()


@pytest.fixture
def ada(app):
    return sign_in(app, ADA)


def _rows(statement) -> list:
    async def read():
        async with async_session_maker() as session:
            return list((await session.execute(statement)).all())

    return asyncio.run(read())


def _write(statement) -> None:
    async def write():
        async with async_session_maker() as session:
            await session.execute(statement)
            await session.commit()

    asyncio.run(write())


def _said(response) -> tuple[int, dict]:
    return response.status_code, response.json()


def _live_tokens(node_id: str) -> int:
    return len(_rows(select(NodeToken.id).where(NodeToken.node_id == node_id, NodeToken.revoked_at.is_(None))))


def _events(node_id: str) -> list:
    return _rows(select(NodeEvent.kind, NodeEvent.epoch).where(NodeEvent.node_id == node_id).order_by(NodeEvent.id))


def test_an_approved_computer_becomes_its_owners_node(app, ada):
    codes = start(app).json()
    assert codes["verification_uri_complete"] == f"https://{HOST_APP}/link/{codes['user_code']}"
    assert (codes["expires_in"], poll(app, codes["device_code"])) == (900, {"status": "pending", "interval": 5})
    # Too soon, twice: each adds to the wait, and the longer one stays.
    assert poll(app, codes["device_code"]) == {"status": "slow_down", "interval": 10}
    assert poll(app, codes["device_code"]) == {"status": "slow_down", "interval": 15}
    assert _said(register(app, codes["device_code"])) == INVALID

    device = approved(app, ada)
    assert poll(app, device) == {"status": "approved", "interval": 5}
    assert _said(register(app, device, OTHER_MACHINE)) == INVALID
    registered = register(app, device).json()
    node_id = registered["node_id"]

    assert _rows(select(Node.node_id, Node.status, Node.publication, Node.remote_management_version)) == [
        (node_id, "active", "public", None)
    ]
    assert _rows(select(NodeClaim.user_id, NodeClaim.email, NodeClaim.verified)) == [(user_id_of(ADA), ADA, True)]
    assert _rows(select(Desktop.machine_hash, Desktop.epoch, Desktop.trust_state, Desktop.anchor_rx_lat)) == [
        (MACHINE, 1, "probation", CONFIG["rx_lat"])
    ]
    assert _rows(select(NodeConfig.version, NodeConfig.tx_callsign)) == [(1, "Crystal Palace")]
    assert _events(node_id) == [("linked", 1)]

    alive = beat(app, registered["token"])
    assert (alive.status_code, alive.json()["claim_state"], alive.json()["node_ref"]) == (
        200,
        "owned",
        registered["node_ref"],
    )
    # Nobody but the account that linked it is ever offered it, not even once it
    # has no owner.
    headers = {"Authorization": f"Bearer {registered['token']}", "Retina-Machine-Id": MACHINE}
    for owner in (user_id_of(ADA), None):
        _write(update(NodeClaim).values(user_id=owner))
        assert app.put("/v1/nodes/claim", json={"email": ADA}, headers=headers).status_code == 409
        assert app.post("/v1/nodes/claim/resend", headers=headers).status_code == 409


def test_a_token_is_good_on_its_own_computer_only(app, ada):
    _node_id, bearer = link(app, ada)
    for machine in (OTHER_MACHINE, None, b"\xe9"):
        assert _said(beat(app, bearer, machine)) == WRONG_MACHINE
    assert _rows(select(NodeToken.last_used_at)) == [(None,)]
    assert beat(app, bearer).status_code == 200


def test_the_first_request_gets_through_while_somebody_else_is_writing(app, ada):
    node_id, bearer = link(app, ada)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {bearer}".encode())]})

    async def ask():
        # An engine of its own that doesn't wait for the lock, so the shared
        # connections keep their timeout.
        impatient = create_async_engine(engine.url, poolclass=NullPool, connect_args={"timeout": 0})
        other = sqlite3.connect(engine.url.database, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            async with AsyncSession(impatient, expire_on_commit=False) as session:
                return await bearer_node(request, session, MACHINE)
        finally:
            other.close()

    assert asyncio.run(ask()) == node_id
    assert request.state.desktop_token == token_hash(bearer)
    assert _rows(select(NodeToken.last_used_at)) == [(None,)]


def test_a_node_that_is_not_a_desktop_is_not_asked_which_computer_it_is(node_client, registered_node):
    bearer, _node_id = registered_node
    assert beat(node_client, bearer, None).status_code == 200
    assert beat(node_client, bearer, OTHER_MACHINE).status_code == 200


def test_a_code_ends_when_it_is_refused_or_its_time_is_up(app, ada):
    refused, late, too_late = start(app).json(), start(app).json(), approved(app, ada)
    assert app.post(f"/api/link/{refused['user_code']}/deny").status_code == 200
    assert poll(app, refused["device_code"])["status"] == "denied"
    assert _said(register(app, refused["device_code"])) == INVALID

    _write(update(NodeLinkRequest).values(expires_at=time.time() - 1))
    for code in (late["device_code"], too_late, "no such code"):
        assert poll(app, code)["status"] == "expired"
        assert _said(register(app, code)) == INVALID
    assert _rows(select(Node.node_id)) == []


def test_the_same_computer_comes_back_to_its_node(app, ada):
    node_id, before = link(app, ada)
    first, second = (approved(app, ada, choice="same", node_id=node_id) for _ in range(2))
    assert register(app, first).json()["node_id"] == node_id
    assert beat(app, before).status_code == 401
    assert _events(node_id) == [("linked", 1), ("linked_again", 2)]

    # Only the last to register may do it over.
    assert register(app, second).json()["node_id"] == node_id
    assert _said(register(app, first)) == INVALID
    assert _live_tokens(node_id) == 1

    # Another account is given a node of its own, and told nothing of Ada's.
    theirs, _bearer = link(app, sign_in(app, BOB))
    assert theirs != node_id
    assert dict(_rows(select(NodeClaim.node_id, NodeClaim.email))) == {node_id: ADA, theirs: BOB}


def test_a_location_hidden_on_the_site_stays_hidden_when_the_computer_is_set_up_again(app, ada):
    node_id, _bearer = link(app, ada)
    as_user(app, ada)
    assert app.patch(f"/api/auth/me/nodes/{node_id}", json={"location_private": True}).status_code == 200
    later = {"version": "2", "accepted_at": "2099-01-01T00:00:00Z"}
    agreements = {"licence": later, "publication": {**later, "choice": "public"}}
    link(app, ada, choice="same", node_id=node_id, agreements=agreements)
    assert _rows(select(Node.publication, Node.publication_version, Node.licence_version)) == [("private", None, "2")]


def test_another_computer_takes_a_node_over_when_it_registers(app, ada):
    node_id, old = link(app, ada)
    # Two computers approved for one node: the last to register has it.
    second = approved(app, ada, OTHER_MACHINE, "replace", node_id)
    third = approved(app, ada, "c" * 64, "replace", node_id)
    assert beat(app, old).status_code == 200

    taken = register(app, second, OTHER_MACHINE).json()
    assert taken["node_id"] == node_id
    assert beat(app, old).status_code == 401
    assert beat(app, taken["token"], OTHER_MACHINE).status_code == 200

    last = register(app, third, "c" * 64).json()
    assert beat(app, taken["token"], OTHER_MACHINE).status_code == 401
    assert _said(register(app, second, OTHER_MACHINE)) == INVALID
    assert beat(app, last["token"], "c" * 64).status_code == 200
    assert _live_tokens(node_id) == 1
    assert _events(node_id) == [("linked", 1), ("replaced", 2), ("replaced", 3)]


def test_a_lost_answer_can_be_asked_for_again_until_its_token_is_used(app, ada):
    device = approved(app, ada)
    lost = register(app, device).json()
    assert poll(app, device)["status"] == "approved"
    again = register(app, device).json()
    assert (again["node_id"], again["node_ref"]) == (lost["node_id"], lost["node_ref"])
    assert _events(lost["node_id"]) == [("linked", 1)]
    assert beat(app, lost["token"]).status_code == 401

    # One that says it stands somewhere else is measured from there.
    moved = register(app, device, config={**CONFIG, "rx_lat": 52.0}).json()
    assert _rows(select(Desktop.epoch, Desktop.anchor_rx_lat)) == [(2, 52.0)]

    assert beat(app, moved["token"]).status_code == 200
    assert poll(app, device)["status"] == "expired"
    assert _said(register(app, device)) == INVALID
    assert beat(app, moved["token"]).status_code == 200


def test_two_registrations_at_once_make_one_node(app, ada):
    import main

    device = approved(app, ada)
    together = threading.Barrier(4)

    def _register(_n: int):
        client = TestClient(main.app, raise_server_exceptions=False)
        together.wait()
        return register(client, device)

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(_register, range(4)))
    assert [answer.status_code for answer in answers] == [200] * 4
    [(node_id,)] = _rows(select(Node.node_id))
    assert {answer.json()["node_id"] for answer in answers} == {node_id}
    assert _live_tokens(node_id) == 1
    assert _events(node_id) == [("linked", 1)]
    assert sorted(beat(app, answer.json()["token"]).status_code for answer in answers) == [200, 401, 401, 401]


@pytest.mark.parametrize(
    ("since", "choice"),
    [("reassigned", "same"), ("blocked", "same"), ("blocked", "new"), ("blocked", "replace"), ("deactivated", "same")],
)
def test_an_approval_does_not_outlive_what_it_rested_on(app, ada, since, choice):
    node_id, bearer = link(app, ada)
    sign_in(app, BOB)
    machine = OTHER_MACHINE if choice == "replace" else MACHINE
    device = approved(app, ada, machine, choice, None if choice == "new" else node_id)
    if since == "reassigned":
        _write(update(NodeClaim).values(user_id=user_id_of(BOB)))
    elif since == "blocked":
        _write(update(Node).values(status="blocked"))
    else:
        _write(update(User).where(User.email == ADA).values(is_active=False))

    assert _said(register(app, device, machine)) == INVALID
    assert _events(node_id) == [("linked", 1)]
    assert _live_tokens(node_id) == 1
    assert beat(app, bearer).status_code == 200


def test_a_refused_registration_leaves_the_approval_good(app, ada):
    device = approved(app, ada)
    bad = register(app, device, config={**CONFIG, "rx_lat": 91})
    assert _said(bad) == (400, {"error": "invalid_config", "detail": "rx_lat"})
    assert _rows(select(Node.node_id)) == []

    async def fill_the_account() -> list[str]:
        async with async_session_maker() as session:
            return [await _desktop(session, n, owner=user_id_of_ada) for n in range(10)]

    user_id_of_ada = user_id_of(ADA)
    has = asyncio.run(fill_the_account())
    assert _said(register(app, device)) == (403, {"error": "desktop_limit"})
    _write(update(Node).where(Node.node_id == has[0]).values(status="retired"))
    assert register(app, device).status_code == 200


def test_one_address_gets_only_so_many_codes(app):
    assert [start(app).status_code for _ in range(5)] == [200] * 5
    refused = start(app)
    assert _said(refused) == (429, {"error": "rate_limited"})
    assert 0 < int(refused.headers["Retry-After"]) <= 900
    # The waiting ones over, twenty an hour are left of which these spend the rest.
    for _ in range(14):
        _write(update(NodeLinkRequest).values(expires_at=0))
        assert start(app).status_code == 200
    _write(update(NodeLinkRequest).values(expires_at=0))
    assert _said(start(app)) == (429, {"error": "rate_limited"})


def test_one_network_cannot_use_up_the_codes_of_everybody(app, monkeypatch):
    def ask(address: str):
        return start(TestClient(app.app, client=(address, 50000)))

    assert [ask(f"2001:db8:0:{n:x}::7").status_code for n in range(20)] == [200] * 20
    refused = ask("2001:db8:0:ffff::7")
    assert _said(refused) == (429, {"error": "rate_limited"})
    assert 0 < int(refused.headers["Retry-After"]) <= 900
    assert [ask(address).status_code for address in ("2001:db8:1::7", "192.0.2.7")] == [200, 200]

    # With no room for anybody, asking again as told costs none of the twenty an hour.
    monkeypatch.setattr(node_linking, "MAX_PENDING", 22)
    assert {(r.status_code, r.headers["Retry-After"]) for r in (ask("192.0.2.8") for _ in range(21))} == {(429, "30")}
    _write(update(NodeLinkRequest).values(expires_at=0))
    assert ask("192.0.2.8").status_code == 200


def test_one_network_cannot_fill_the_count_of_callers(app, monkeypatch):
    def ask(address: str) -> int:
        return start(TestClient(app.app, client=(address, 50000))).status_code

    monkeypatch.setattr(node_linking, "_sources", FixedWindowCounters(time.monotonic, 90, refuse_when_full=True))
    network = [f"2001:db8:0:{n:x}::7" for n in range(100)]
    # Refused first for the codes the others have waiting, then for the eighty an hour.
    for waiting, given, elsewhere in ((20, 20, "192.0.2.7"), (1000, 60, "192.0.2.8")):
        monkeypatch.setattr(node_linking, "MAX_PENDING_PER_IPV6_48", waiting)
        assert [ask(address) for address in network].count(200) == given
        assert ask(elsewhere) == 200

    # One that asks far too often costs its neighbours no more than its own twenty.
    assert {ask("2001:db8:1::7") for _ in range(100)} == {200, 429}
    assert ask("2001:db8:1:1::7") == 200


def test_nothing_is_there_while_linking_is_off(app, monkeypatch):
    monkeypatch.delenv("DESKTOP_LINKING_ENABLED")
    for path in ("", "/poll", "/register"):
        assert _said(app.post(f"/v1/nodes/link{path}", json={"anything": 1})) == (404, {"error": "not_found"})
