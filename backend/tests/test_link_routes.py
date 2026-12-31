"""An owner answering a computer that asks to be linked (/api/link/{code}), and
unlinking one and linking it back.

Through the app, its own database and the computer's side of the API
(tests/desktop_helpers.py), with requests answered by their session alone.
"""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from core import node_links
from core.auth import get_user_tenures
from core.nodes import Desktop, Node, NodeClaim, NodeConfig, NodeEvent, NodeReport, NodeToken
from core.users import async_session_maker
from services import desktop_unlink
from services.node_rate_limits import link_code_limiter
from tests.desktop_helpers import (
    MACHINE,
    OTHER_MACHINE,
    answer,
    approved,
    beat,
    link,
    open_linking,
    start,
)
from tests.owner_helpers import as_user, sign_in, user_id_of
from tests.test_desktops import _desktop

ADA = "ada@example.com"
BOB = "bob@example.com"
WRONG = "BBBB-BBBB"


@pytest.fixture(autouse=True)
def _linking_open(monkeypatch):
    open_linking(monkeypatch)
    link_code_limiter.reset()
    yield
    link_code_limiter.reset()
    # conftest.py leaves these, and they would hold on to their nodes.
    _run(delete(NodeReport))


def _code(client, machine=MACHINE) -> str:
    """The code on the screen of a computer that asked just now."""
    return start(client, machine).json()["user_code"]


def _look(client, token, code: str):
    as_user(client, token)
    return client.get(f"/api/link/{code}")


def _deny(client, token, code: str):
    as_user(client, token)
    return client.post(f"/api/link/{code}/deny")


def _refusal(response) -> tuple[int, str | None]:
    body = response.json()
    assert body.get("detail"), body
    return response.status_code, body.get("code")


def _nodes(client, token) -> dict[str, dict]:
    as_user(client, token)
    return {node["node_id"]: node for node in client.get("/api/auth/me/nodes").json()}


def _unlink(client, token, node_id: str):
    as_user(client, token)
    return client.delete(f"/api/auth/me/nodes/{node_id}/claim")


def _run(statement) -> list:
    """What `statement` answers, committed."""

    async def _execute():
        async with async_session_maker() as session:
            result = await session.execute(statement)
            rows = list(result.scalars()) if statement.is_select else []
            await session.commit()
            return rows

    return asyncio.run(_execute())


def _block(node_id: str) -> None:
    _run(update(Node).where(Node.node_id == node_id).values(status="blocked"))


def test_the_page_names_a_computer_to_its_owner_and_to_nobody_else(client):
    ada, bob = sign_in(client, ADA), sign_in(client, BOB)
    here, bearer = link(client, ada)
    there, _ = link(client, ada, OTHER_MACHINE)
    as_user(client, ada)
    client.patch(f"/api/auth/me/nodes/{here}", json={"name": "Attic"})
    assert beat(client, bearer).status_code == 200
    code = _code(client)

    seen = _look(client, ada, code.replace("-", "").lower()).json()

    assert (seen["code"], seen["system"], seen["app_version"]) == (code, "macOS", "0.2.0")
    [mine] = seen["recognised"]
    assert datetime.fromisoformat(mine.pop("last_seen_at")) > datetime.now(UTC) - timedelta(minutes=1)
    assert mine == {"node_id": here, "name": "Attic", "online": True, "linked": True}
    assert [node["node_id"] for node in seen["replaceable"]] == [there]
    assert (seen["blocked"], seen["limit"], seen["limit_reached"]) == (False, 10, False)

    _block(here)
    assert _look(client, bob, code).json() == {**seen, "recognised": [], "replaceable": []}


def test_the_page_says_whether_the_computer_asked_from_the_same_network(client):
    ada = sign_in(client, ADA)
    at_home, elsewhere, over_ipv6 = (
        TestClient(client.app, client=(address, 50000)) for address in ("192.0.2.7", "198.51.100.7", "2001:db8::7")
    )
    code = _code(at_home)

    told = [_look(asker, ada, code).json()["same_network"] for asker in (at_home, elsewhere, over_ipv6)]

    assert told == [True, False, None]


def test_the_first_answer_stands(client):
    ada, bob = sign_in(client, ADA), sign_in(client, BOB)
    denied, linked = _code(client), _code(client)
    assert _deny(client, ada, denied).json() == {"status": "denied"}
    assert answer(client, ada, linked).json() == {"status": "approved"}
    for code in (denied, linked):
        for again in (_look(client, bob, code), answer(client, bob, code), _deny(client, bob, code)):
            assert _refusal(again) == (409, "link_answered")

    wanted = _code(client)
    clients = [TestClient(client.app) for _ in range(4)]
    with ThreadPoolExecutor(len(clients)) as pool:
        answers = list(pool.map(lambda one: answer(one, ada, wanted).status_code, clients))
    assert sorted(answers) == [200, 409, 409, 409]


def test_wrong_codes_run_out_for_the_account_and_for_the_network(client):
    ada, bob, eve = (sign_in(client, email) for email in (ADA, BOB, "eve@example.com"))
    code = _code(client)
    for _ in range(12):
        assert _look(client, ada, code).status_code == 200
    asks = (_look, answer, _deny)
    for n in range(10):
        assert _refusal(asks[n % 3](client, ada, WRONG if n else "no code")) == (404, "link_not_found")

    refused = _look(client, ada, code)
    assert _refusal(refused) == (429, "too_many_tries")
    assert 0 < int(refused.headers["Retry-After"]) <= 900
    assert _look(client, bob, code).status_code == 200

    for token in (bob, eve):
        for _ in range(10):
            _look(client, token, WRONG)
    assert _refusal(answer(client, sign_in(client, "dan@example.com"), code)) == (429, "too_many_tries")


def test_a_code_is_gone_when_its_time_is_up(client, monkeypatch):
    ada = sign_in(client, ADA)
    code = _code(client)
    monkeypatch.setattr("services.link_approval.time.time", lambda: datetime.now(UTC).timestamp() + 901)

    for late in (_look(client, ada, code), answer(client, ada, code), _deny(client, ada, code)):
        assert _refusal(late) == (404, "link_not_found")


def test_only_an_accounts_own_computer_can_be_chosen(client):
    ada, bob = sign_in(client, ADA), sign_in(client, BOB)
    adas, _ = link(client, ada)
    bobs, _ = link(client, bob, OTHER_MACHINE)
    code = _code(client)

    # Somebody else's, their own on another computer, and choices that say two things.
    for choice, node_id in (("same", adas), ("replace", adas), ("same", bobs), ("new", bobs), ("replace", None)):
        assert _refusal(answer(client, bob, code, choice, node_id)) == (409, "link_choice")
    assert answer(client, bob, code, "replace", bobs).status_code == 200
    # Approved, and running on until the other computer registers.
    assert _nodes(client, bob)[bobs]["desktop"]["epoch"] == 1


def test_an_approval_waiting_for_its_computer_takes_a_place(client):
    ada = sign_in(client, ADA)
    owner = user_id_of(ADA)

    async def _nine():
        async with async_session_maker() as session:
            return [await _desktop(session, n, owner=owner) for n in range(9)]

    mine = asyncio.run(_nine())
    approved(client, ada)
    code = _code(client)

    assert _look(client, ada, code).json()["limit_reached"] is True
    assert _refusal(answer(client, ada, code)) == (403, "desktop_limit")
    assert answer(client, ada, code, "replace", mine[0]).status_code == 200


def test_a_blocked_computer_cannot_be_linked_and_unlinking_it_is_no_way_around(client):
    ada = sign_in(client, ADA)
    blocked, _ = link(client, ada)
    other, _ = link(client, ada, OTHER_MACHINE)
    _block(blocked)
    assert _unlink(client, ada, blocked).status_code == 200
    assert _run(select(Node.status).where(Node.node_id == blocked)) == ["blocked"]
    code = _code(client)

    seen = _look(client, ada, code).json()
    assert (seen["blocked"], seen["recognised"]) == (True, [])
    for choice, node_id in (("new", None), ("same", blocked), ("replace", other)):
        assert _refusal(answer(client, ada, code, choice, node_id)) == (403, "node_blocked")
    assert _refusal(answer(client, ada, _code(client, "c" * 64), "replace", blocked)) == (409, "link_choice")


def test_an_unlinked_computer_stops_and_only_its_owner_links_it_back_to_the_same_node(client):
    ada, bob = sign_in(client, ADA), sign_in(client, BOB)
    node_id, bearer = link(client, ada)
    owner = user_id_of(ADA)
    listed = _nodes(client, ada)[node_id]["desktop"]
    assert datetime.fromisoformat(listed.pop("linked_at")) > datetime.now(UTC) - timedelta(minutes=1)
    assert listed == {
        "trust_state": "probation",
        "system": "macOS",
        "device_type": "desktop-macos-arm64",
        "app_version": "0.2.0",
        "epoch": 1,
    }
    since = asyncio.run(get_user_tenures(owner))[node_id]

    assert asyncio.run(desktop_unlink.unlink(node_id, user_id_of(BOB))) is False
    assert beat(client, bearer).status_code == 200
    assert _unlink(client, ada, node_id).json() == {"ok": True}

    assert beat(client, bearer).status_code == 401
    assert _run(select(NodeToken.revoked_reason)) == ["unlinked"]
    assert _nodes(client, ada) == {}
    assert _run(select(Node.status)) == ["retired"]
    assert _run(select(NodeConfig.node_id)) == [node_id]
    code = _code(client)
    assert _look(client, bob, code).json()["recognised"] == []
    assert _refusal(answer(client, bob, code, "same", node_id)) == (409, "link_choice")
    [mine] = _look(client, ada, code).json()["recognised"]
    assert (mine["node_id"], mine["linked"], mine["online"]) == (node_id, False, False)

    again, bearer = link(client, ada, choice="same", node_id=node_id)
    assert again == node_id
    assert beat(client, bearer).status_code == 200
    assert _nodes(client, ada)[node_id]["desktop"]["epoch"] == 2
    assert asyncio.run(get_user_tenures(owner))[node_id] == since
    events = _run(select(NodeEvent.kind).order_by(NodeEvent.id)), _run(select(NodeEvent.epoch).order_by(NodeEvent.id))
    assert events == (["linked", "unlinked", "linked_again"], [1, 1, 2])


def test_a_desktop_known_from_another_servers_registry_alone_is_unlinked_too(client):
    ada = sign_in(client, ADA)
    node_id, _ = link(client, ada)
    _run(delete(Desktop))

    assert _nodes(client, ada)[node_id]["desktop"] is None
    assert _unlink(client, ada, node_id).status_code == 200
    assert _run(select(Node.status)) == ["retired"]
    assert _run(select(NodeClaim.node_id)) == []


def test_only_a_signed_in_account_answers_and_only_where_linking_is_on(client, monkeypatch):
    ada = sign_in(client, ADA)
    code = _code(client)
    asks = (_look, answer, _deny)
    assert [ask(client, None, code).status_code for ask in asks] == [401, 401, 401]
    as_user(client, ada)
    assert client.get("/api/auth/me").json()["desktop_linking_enabled"] is True

    monkeypatch.setenv("DESKTOP_LINKING_ENABLED", "true")

    assert [ask(client, ada, code).status_code for ask in asks] == [404, 404, 404]
    assert client.get("/api/auth/me").json()["desktop_linking_enabled"] is False
    [state] = _run(select(node_links.NodeLinkRequest.state))
    assert state == node_links.PENDING


@pytest.mark.parametrize(
    ("path", "logged"),
    [
        ("/api/link/WDJB-MJHT", "/api/link/***"),
        ("/api/link/WDJB-MJHT/approve?from=mail", "/api/link/***/approve?from=mail"),
        ("/api/links?next=/api/link/WDJB-MJHT", "/api/links?next=/api/link/WDJB-MJHT"),
    ],
)
def test_the_access_log_keeps_no_code(caplog, path, logged):
    import main  # noqa: F401  it is what adds the filter

    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "192.0.2.7:1", "GET", path, "1.1", 200)

    assert caplog.messages == [f'192.0.2.7:1 - "GET {logged} HTTP/1.1" 200']
