"""A desktop's trust, through the app: an administrator graduates one epoch of
it, and a node that really moves starts the next one, on probation, by itself."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from core import state
from core.nodes import Desktop, Node, NodeClaim, NodeConfig, NodeEvent, NodeLabel
from core.users import async_session_maker
from routes import node_config
from services import desktop_trust, node_auth, node_sites, probation, publication
from services.node_config import validate_config
from services.node_rate_limits import token_rate_limiter
from services.public_location import public_latlon
from tests.test_node_config_endpoint import CONFIG
from tests.test_polled_radar_graduation import _ADMIN, _FLEET, _RADAR, _run
from tests.test_polled_radar_graduation import _seed as _seed_radar

_NODE = "dsk0a1b2c3d"
_REF = "nde0a1b2c3d4e5f"
_MACHINE = "a" * 64
_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
_NOWHERE = {"tx_lat": None, "tx_lon": None}
_LINKED = "linked 1 owner"


@pytest.fixture(autouse=True)
def _fence_on(monkeypatch):
    monkeypatch.delenv("DESKTOP_PROBATION_ENABLED", raising=False)


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """A fresh allowance per test, as in test_node_config_endpoint.py."""
    token_rate_limiter.reset()
    yield
    token_rate_limiter.reset()


def _claim(node_id: str, owner: str) -> NodeClaim:
    return NodeClaim(node_id=node_id, user_id=owner, email="owner@example.com", verified=True)


def _seed(*, trust_state: str = "graduated", owner: str | None = "owner", status: str = "active", **config) -> str:
    """A desktop at its first epoch, and its token."""

    async def _go():
        async with async_session_maker() as session:
            session.add(Node(node_id=_NODE, node_ref=_REF, status=status, active_config_version=1, last_seen_at=_NOW))
            await session.flush()
            declared = validate_config(CONFIG | config)
            desktop = Desktop(node_id=_NODE, machine_hash=_MACHINE, device_type="desktop-macos-arm64", linked_at=_NOW)
            session.add_all([NodeConfig(node_id=_NODE, version=1, **declared), desktop])
            if owner is not None:
                session.add(_claim(_NODE, owner))
                session.add(NodeLabel(node_id=_NODE, user_id=owner, label="Roof"))
            await session.flush()
            await desktop_trust.start_epoch(session, desktop, declared, kind="linked", actor="owner", now=_NOW)
            desktop.trust_state = trust_state
            token = await node_auth.mint_token(session, _NODE)
            await session.commit()
            return token

    token = _run(_go())
    probation.invalidate()
    return token


def _send(client, token: str, **change) -> None:
    headers = {"Authorization": f"Bearer {token}", "Retina-Machine-Id": _MACHINE}
    assert client.put("/v1/nodes/config", headers=headers, json=CONFIG | change).status_code == 200


def _beats(client, token: str, boots: str) -> list[int]:
    """The answers to a heartbeat from each of these processes, one letter each."""
    headers = {"Authorization": f"Bearer {token}", "Retina-Machine-Id": _MACHINE}
    beat = {"state": "streaming", "uptime_s": 1, "config_version": 1}
    sent = [client.post("/v1/nodes/heartbeat", headers=headers, json=beat | {"boot_id": b * 16}) for b in boots]
    return [r.status_code for r in sent]


def _decide(client, trust_state: str, epoch: int = 1, *, node_id: str = _NODE, among: str = "desktops"):
    return client.put(f"/api/admin/{among}/{node_id}/trust", json={"trust_state": trust_state, "epoch": epoch})


def _held(client) -> tuple:
    """The epoch, its trust and every event, newest first."""
    [row] = client.get("/api/admin/desktops").json()
    events = [f"{event['kind']} {event['epoch']} {event['actor']}" for event in row["events"]]
    return row["epoch"], row["trust_state"], events


@pytest.mark.parametrize(
    ("change", "kind"),
    [
        ({"rx_lat": CONFIG["rx_lat"] + 0.0018}, "moved"),
        ({"tx_callsign": "Sutton Coldfield"}, "transmitter_changed"),
        (_NOWHERE, "position_removed"),
    ],
)
def test_a_move_takes_the_approval_away_before_the_pipeline_has_the_new_place(client, monkeypatch, change, kind):
    token = _seed()
    fenced = []

    async def handed_over(_session, node):
        fenced.append(probation.in_probation(node.node_id))

    monkeypatch.setattr(node_config, "register_with_pipeline", handed_over)
    assert not probation.in_probation(_NODE)  # The approval is cached from here on.
    _send(client, token, **change)
    assert fenced == [True]
    assert _held(client) == (2, "probation", [f"{kind} 2 node", _LINKED])


def test_an_approved_desktop_is_at_once_where_its_owners_node_beside_it_is(client, monkeypatch, request):
    request.addfinalizer(node_sites._reset_for_tests)
    node_sites._reset_for_tests()

    async def _the_owner_has_a_fleet_node():
        async with async_session_maker() as session:
            session.add(Node(node_id=_FLEET, node_ref=node_auth.mint_node_ref()))
            await session.flush()
            session.add(_claim(_FLEET, "owner"))
            await session.commit()

    _run(_the_owner_has_a_fleet_node())
    _seed(trust_state="probation")
    lat, lon = CONFIG["rx_lat"] + 0.0005, CONFIG["rx_lon"]
    monkeypatch.setitem(state.connected_nodes, _FLEET, {"config": {"rx_lat": lat, "rx_lon": lon}})
    beside = public_latlon(lat, lon, _FLEET)  # The sites are fresh from here on.
    assert _decide(client, "graduated").status_code == 200
    assert not publication.is_private(_NODE)
    assert public_latlon(CONFIG["rx_lat"], CONFIG["rx_lon"], _NODE) == beside


def test_a_retune_and_corrections_keep_the_approval_until_they_add_up_to_a_move(client):
    token = _seed()
    _send(client, token, fc_hz=584_000_000.0)
    _send(client, token, rx_lat=CONFIG["rx_lat"] + 0.00018, tx_callsign="CRYSTAL PALACE ")
    assert _held(client) == (1, "graduated", [_LINKED])
    # Steps of 40 m: the fourth is the first to be more than 150 m from the start.
    for step in range(1, 6):
        _send(client, token, rx_lat=CONFIG["rx_lat"] + step * 0.00036)
    assert _held(client) == (2, "probation", ["moved 2 node", _LINKED])


def test_a_first_position_belongs_to_the_epoch_that_had_none(client):
    token = _seed(trust_state="probation", tx_callsign=None, **_NOWHERE)
    _send(client, token)
    assert _held(client) == (1, "probation", [_LINKED])
    assert client.get("/api/admin/desktops").json()[0]["has_position"] is True


def test_a_configuration_weighed_against_an_epoch_since_replaced_is_weighed_again(client):
    _seed()
    there = validate_config(CONFIG | {"rx_lat": 51.5})

    async def _go():
        async with async_session_maker() as session, async_session_maker() as owners:
            execute = session.execute

            async def linked_again_after_the_reading(statement):
                session.execute = execute
                read = await execute(statement)
                desktop = await owners.get(Desktop, _NODE)
                await desktop_trust.start_epoch(owners, desktop, there, kind="linked_again", actor="owner")
                await owners.commit()
                return read

            session.execute = linked_again_after_the_reading
            await desktop_trust.follow_config(session, _NODE, there)
            await session.commit()

    _run(_go())
    assert _held(client) == (2, "probation", ["linked_again 2 owner", _LINKED])


def test_a_node_that_keeps_moving_is_held_every_time_but_stops_filling_its_history(client):
    token = _seed()
    for n in range(25):
        _send(client, token, rx_lat=50.0 + n % 2)
    epoch, trust_state, events = _held(client)
    assert (epoch, trust_state) == (26, "probation")
    assert events == [f"moved {n} node" for n in range(21, 1, -1)] + [_LINKED]


def test_two_computers_taking_turns_as_one_node_are_both_stopped(client):
    token = _seed()
    assert not probation.in_probation(_NODE)  # The approval is cached from here on.
    assert _beats(client, token, "ababa") == [200, 200, 200, 200, 401]
    assert probation.in_probation(_NODE)
    assert _beats(client, token, "ba") == [401, 401]
    assert _held(client) == (2, "probation", ["two_computers 2 node", _LINKED])


@pytest.mark.parametrize("boots", ["aababb", "abcdefg", "ababcbcdcd"])
def test_restarts_are_not_a_second_computer(client, boots):
    """One with a late heartbeat of the process before, a loop, and a loop of late ones."""
    token = _seed()
    assert set(_beats(client, token, boots)) == {200}
    assert _held(client) == (1, "graduated", [_LINKED])


def test_an_approval_releases_the_node_at_once_and_can_be_taken_back(client):
    _seed(trust_state="probation")
    assert probation.in_probation(_NODE)
    r = _decide(client, "graduated")
    assert (r.status_code, r.json()) == (200, {"node_id": _NODE, "epoch": 1, "trust_state": "graduated"})
    assert not probation.in_probation(_NODE)
    assert _decide(client, "probation").status_code == 200
    assert probation.in_probation(_NODE)
    assert _held(client)[2] == [f"returned_to_probation 1 {_ADMIN}", f"graduated 1 {_ADMIN}", _LINKED]


@pytest.mark.parametrize(
    ("seeded", "code"),
    [(_NOWHERE, "no_position"), ({"owner": None}, "not_linked"), ({"status": "retired"}, "not_linked")],
)
def test_a_desktop_without_a_position_or_an_owner_is_not_approved(client, seeded, code):
    _seed(trust_state="probation", **seeded)
    r = _decide(client, "graduated")
    assert (r.status_code, r.json()["code"]) == (409, code)
    assert _held(client) == (1, "probation", [_LINKED])


def test_an_approval_that_lost_to_a_move_is_refused(client):
    token = _seed(trust_state="probation")
    shown = _held(client)[0]
    _send(client, token, rx_lat=51.5)
    r = _decide(client, "graduated", shown)
    held = {"code": "epoch_moved", "epoch": 2, "trust_state": "probation"}
    assert (r.status_code, r.json() | held) == (409, r.json())
    assert _held(client) == (2, "probation", ["moved 2 node", _LINKED])


def test_only_administrators_decide_and_only_among_the_desktops(client):
    _seed(trust_state="probation")
    with patch("core.users.AUTH_BYPASS", False):
        assert client.get("/api/admin/desktops").status_code == 401
        assert _decide(client, "graduated").status_code == 401
    _seed_radar(epoch=1)
    assert _decide(client, "graduated", node_id=_RADAR).status_code == 404
    assert _decide(client, "graduated", among="polled-radars").status_code == 404
    assert _held(client) == (1, "probation", [_LINKED])


def test_the_list_shows_a_desktop_as_its_owner_named_it(client):
    _seed()
    at = _NOW.isoformat()
    node = {"node_id": _NODE, "node_ref": _REF, "name": "Roof", "status": "active", "last_seen_at": at}
    computer = {"device_type": "desktop-macos-arm64", "system": "macOS", "app_version": None, "linked_at": at}
    trust = {"epoch": 1, "epoch_started_at": at, "trust_state": "graduated", "has_position": True, "evidence": None}
    owner = {"owner": {"email": "owner@example.com", "signed_in": True}}
    events = {"events": [{"kind": "linked", "epoch": 1, "actor": "owner", "at": at}]}
    assert client.get("/api/admin/desktops").json() == [node | computer | trust | owner | events]


def test_the_list_shows_the_newest_fifty_events_of_each_desktop(client):
    _seed()

    async def _go():
        async with async_session_maker() as session:
            session.add(Node(node_id="dsk1f2e3d4c", node_ref="nde1f2e3d4c5b6a7"))
            await session.flush()
            session.add(Desktop(node_id="dsk1f2e3d4c", device_type="desktop-macos-arm64", linked_at=_NOW))
            for node_id, epoch in [("dsk1f2e3d4c", 1), ("dsk1f2e3d4c", 2)] + [(_NODE, n) for n in range(2, 61)]:
                session.add(NodeEvent(node_id=node_id, kind="moved", epoch=epoch, actor="node"))
            await session.commit()

    _run(_go())
    shown = {row["node_id"]: [e["epoch"] for e in row["events"]] for row in client.get("/api/admin/desktops").json()}
    assert shown == {_NODE: list(range(60, 10, -1)), "dsk1f2e3d4c": [2, 1]}
