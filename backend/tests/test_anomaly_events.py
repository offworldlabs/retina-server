"""The anomaly log records flags from the published feed, per fleet."""

import asyncio

import orjson

from core import state
from services import anomaly_events, publication
from services.tasks.aircraft_flush import _flush_once
from tests.ownership_helpers import register_node_row
from tests.route_helpers import entitled_key_headers

REAL, SYNTH = "test-real-1", "synth-node-1"


def _nodes(*extra: str) -> None:
    for node_id, synthetic in ((REAL, False), (SYNTH, True), *((n, False) for n in extra)):
        state.connected_nodes[node_id] = {"is_synthetic": synthetic, "status": "active"}


def _ac(hex_code: str, node_id: str, *types: str, **extra) -> dict:
    return {
        "hex": hex_code,
        "node_id": node_id,
        "lat": 34.85,
        "lon": -82.4,
        "alt_baro": 12000,
        "is_anomalous": bool(types),
        "anomaly_types": list(types),
        **extra,
    }


def _flush(*aircraft: dict) -> None:
    _flush_once({"aircraft": list(aircraft)})


def test_a_real_flag_is_logged_once_with_its_fleet_and_nodes():
    _nodes()
    _flush(_ac("abc123", REAL, "supersonic"))
    _flush(_ac("abc123", REAL, "supersonic"))
    [event] = state.anomaly_log
    assert {k: event[k] for k in ("hex", "reason", "fleet", "source", "anomaly_types", "alt_baro")} == {
        "hex": "abc123",
        "reason": "supersonic",
        "fleet": "real",
        "source": "tracker",
        "anomaly_types": ["supersonic"],
        "alt_baro": 12000,
    }
    # The node as the real-only feed published it (its ref), not as the pipeline knows it.
    [published] = orjson.loads(state.latest_real_aircraft_json_bytes)["aircraft"]
    assert "node_id" not in published
    assert event["node_refs"] == [published["node_ref"]]


def test_each_new_type_on_a_flagged_target_is_its_own_event():
    _nodes()
    _flush(_ac("abc123", REAL, "supersonic"))
    _flush(_ac("abc123", REAL, "supersonic", "altitude_jump"))
    assert [e["reason"] for e in state.anomaly_log] == ["supersonic", "altitude_jump"]


def test_a_synthetic_flag_is_logged_as_synthetic():
    _nodes()
    _flush(_ac("abc123", REAL, "supersonic"), _ac("def456", SYNTH, "long_hover"))
    assert {(e["hex"], e["fleet"]) for e in state.anomaly_log} == {("abc123", "real"), ("def456", "synthetic")}


def test_an_unflagged_feed_logs_nothing():
    _nodes()
    _flush(_ac("abc123", REAL), _ac("def456", SYNTH))
    assert state.anomaly_log == []


def test_a_flag_back_after_the_gap_is_a_new_event_and_a_brief_drop_is_not():
    _nodes()
    flagged = {"aircraft": [_ac("abc123", REAL, "supersonic")]}
    real_only = {"aircraft": [{**flagged["aircraft"][0]}]}
    with state.anomaly_lock:
        assert anomaly_events.record_feed_flags(flagged, real_only, now=1000.0) == 1
        empty = {"aircraft": []}
        anomaly_events.record_feed_flags(empty, empty, now=1000.0 + anomaly_events.ANOMALY_RELOG_GAP_S / 2)
        assert (
            anomaly_events.record_feed_flags(flagged, real_only, now=1000.0 + anomaly_events.ANOMALY_RELOG_GAP_S) == 0
        )
        later = 1000.0 + 3 * anomaly_events.ANOMALY_RELOG_GAP_S
        anomaly_events.record_feed_flags(empty, empty, now=later)
        assert anomaly_events.record_feed_flags(flagged, real_only, now=later + 1) == 1


def test_each_fleet_keeps_its_own_cap(monkeypatch):
    monkeypatch.setattr(state, "ANOMALY_LOG_MAX", 3)
    with state.anomaly_lock:
        anomaly_events.append_event({"hex": "r1", "fleet": "real"})
        for i in range(5):
            anomaly_events.append_event({"hex": f"s{i}", "fleet": "synthetic"})
        anomaly_events.append_event({"hex": "legacy"})  # pre-fleet snapshot row: synthetic
    assert [e["hex"] for e in state.anomaly_log] == ["r1", "s3", "s4", "legacy"]


def test_a_private_nodes_flag_is_not_logged():
    priv = "test-real-private"
    _nodes(priv)
    asyncio.run(register_node_row(priv, "private"))
    publication.invalidate()
    _flush(_ac("abc123", priv, "supersonic"))
    assert state.anomaly_log == []


def test_a_key_is_shown_the_real_events_only(client):
    _nodes()
    _flush(_ac("abc123", REAL, "supersonic"), _ac("def456", SYNTH, "long_hover"))
    with state.anomaly_lock:
        anomaly_events.append_event({"hex": "SIM001", "ts": 1.0, "reason": "anomalous_behavior"})
    key = asyncio.run(entitled_key_headers("analyst@example.com"))

    internal = client.get("/api/radar/anomalies").json()
    assert internal["summary"]["total_events"] == 3
    keyed = client.get("/api/radar/anomalies", headers=key).json()
    assert [(e["hex"], e["fleet"]) for e in keyed["recent_events"]] == [("abc123", "real")]
    assert keyed["summary"]["unique_hexes"] == 1
