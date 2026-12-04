"""Which published objects alert, split real vs synthetic, and their motion state."""

import numpy as np
import orjson
import pytest

from core import state
from services.anomaly_alert_source import AnomalySource
from services.id_utils import multinode_hex_from_key

T = 1_800_000_000.0


def _entry(hex_code, **fields):
    """A flagged published entry at a made-up spot; a field given as None is left out."""
    entry = {
        "hex": hex_code,
        "lat": 45.0,
        "lon": 10.0,
        "alt_geom": 10000,
        "gs": 400.0,
        "track": 90.0,
        "seen": 0.0,
        "is_anomalous": True,
        "anomaly_types": ["supersonic"],
        "multinode": False,
    }
    entry.update(fields)
    return {k: v for k, v in entry.items() if v is not None}


def _publish(real=(), public=(), now=T):
    state.latest_real_aircraft_json_bytes = orjson.dumps({"now": now, "aircraft": list(real)})
    state.latest_aircraft_json_public = {"now": now, "aircraft": list(public)}


def _scan(source=None, *, now=T, include_synthetic=False, types=None):
    return (source or AnomalySource()).scan(now=now, include_synthetic=include_synthetic, types=types)


def test_flag_in_real_only_frame_is_a_real_object():
    _publish(real=[_entry("abc123")])
    assert [(o.object_id, o.fleet, o.anomaly_types) for o in _scan()] == [("abc123", "real", ("supersonic",))]


def test_flag_only_in_public_frame_is_synthetic_and_only_on_request():
    solved = {"multinode": True, "solve_lat": 44.99, "solve_lon": 9.99}
    _publish(
        real=[_entry("aaa111", seen=2.0, **solved)],
        public=[_entry("aaa111", **solved), _entry("bbb222")],
    )
    assert [o.object_id for o in _scan()] == ["aaa111"]
    objs = _scan(include_synthetic=True)
    assert [(o.object_id, o.fleet) for o in objs] == [("aaa111", "real"), ("bbb222", "synthetic")]
    assert objs[0].state.t == T - 2.0


def test_simulator_flag_stores_never_trigger_alone():
    _publish(public=[_entry("ccc333", is_anomalous=False, anomaly_types=[])])
    state.anomaly_hexes.update({"ccc333", "ccc334"})
    state.anomaly_log.append({"hex": "ccc334", "reason": "anomalous_behavior"})
    state.ground_truth_meta["ccc334"] = {"object_type": "drone", "is_anomalous": True}
    assert _scan(include_synthetic=True) == []
    state.ground_truth_meta["ccc333"] = {"object_type": "drone", "is_anomalous": True}
    assert _scan() == []


def test_simulator_flag_alerts_its_published_entry_as_synthetic_on_request():
    state.ground_truth_meta["5a0001"] = {"is_anomalous": True, "anomaly_event": "orbit"}
    state.ground_truth_meta["5a0002"] = {"is_anomalous": True, "anomaly_event": "Orbit!"}
    calm = {"is_anomalous": False, "anomaly_types": []}
    solve = _entry("mn0001", ground_truth_hex="5a0001", predecessor_hex="mn0000", multinode=True, **calm)
    _publish(public=[solve, _entry("5a0002", **calm)])
    assert _scan() == []
    assert [(o.object_id, o.fleet, o.anomaly_types, o.predecessor_id) for o in _scan(include_synthetic=True)] == [
        ("5a0002", "synthetic", ("unspecified",), None),
        ("mn0001", "synthetic", ("orbit",), "mn0000"),
    ]
    # A hex anywhere in the real-only frame is a real object, which a simulator flag never alerts.
    _publish(real=[_entry("mn0001", **calm)], public=[solve])
    assert _scan() == _scan(include_synthetic=True) == []


def test_a_solve_and_the_entry_it_is_linked_to_are_one_object_with_the_entrys_id():
    state.ground_truth_meta["5a0e40"] = {"is_anomalous": True, "anomaly_event": "hijack"}
    calm = {"is_anomalous": False, "anomaly_types": []}
    _publish(public=[_entry("mn0003", ground_truth_hex="5a0e40", multinode=True, **calm), _entry("5a0e40", **calm)])
    assert [(o.object_id, o.fleet, o.anomaly_types) for o in _scan(include_synthetic=True)] == [
        ("5a0e40", "synthetic", ("hijack",))
    ]


def test_a_solve_carrying_a_transponder_hex_and_that_transponder_entry_are_one_object_of_both_types():
    solve = _entry("mn0004", multinode=True, adsb_hex="A1B2C3", anomaly_types=["altitude_jump"], seen=3.0)
    _publish(real=[solve, _entry("a1b2c3", anomaly_types=["supersonic"])])
    assert [(o.object_id, o.anomaly_types) for o in _scan()] == [("a1b2c3", ("altitude_jump", "supersonic"))]
    assert [o.object_id for o in _scan(types=frozenset({"altitude_jump"}))] == ["a1b2c3"]


def test_an_object_keeps_its_episode_when_another_entry_of_it_takes_over_its_id():
    source = AnomalySource()
    solve = _entry("mn0004", multinode=True, adsb_hex="a1b2c3", seen=3.0)

    def returned(entries, at):
        _publish(real=entries, now=T + at)
        return [(o.object_id, o.predecessor_id) for o in _scan(source, now=T + at)]

    assert returned([solve, _entry("a1b2c3")], 0) == [("a1b2c3", None)]
    assert returned([solve], 5) == [("mn0004", "a1b2c3")]
    assert returned([solve], 10) == [("mn0004", None)]
    assert returned([solve, _entry("a1b2c3")], 15) == [("a1b2c3", "mn0004")]


def test_entries_of_different_objects_stay_different_objects():
    # A simulator's object id is no transponder hex: two solves naming one are not one aircraft.
    sim = {"multinode": True, "adsb_hex": "obj-01373"}
    _publish(real=[_entry("mn0005", multinode=True, adsb_hex="a1b2c3"), _entry("a1b2c4"), _entry("mn0006", **sim)])
    assert [o.object_id for o in _scan()] == ["a1b2c4", "mn0005", "mn0006"]
    _publish(real=[_entry("mn0006", **sim), _entry("mn0007", **sim)])
    assert [o.object_id for o in _scan()] == ["mn0006", "mn0007"]


def test_unredacted_frame_never_triggers():
    state.latest_aircraft_json = {"now": T, "aircraft": [_entry("ddd444")]}
    assert _scan(include_synthetic=True) == []


def test_types_filter_and_untyped_flag():
    _publish(real=[_entry("eee555", anomaly_types=[]), _entry("fff666", anomaly_types=["supersonic", "altitude_jump"])])
    untyped = ("eee555", ("unspecified",))
    typed = ("fff666", ("altitude_jump", "supersonic"))

    def kept(types):
        return [(o.object_id, o.anomaly_types) for o in _scan(types=types)]

    assert kept(None) == [untyped, typed]
    assert kept(frozenset({"unspecified"})) == [untyped]
    assert kept(frozenset({"supersonic"})) == [typed]
    assert kept(frozenset({"long_hover"})) == []


def test_unplaceable_and_stale_fixes_are_skipped():
    _publish(
        real=[
            _entry("a00001", lat=None, lon=None),
            _entry("a00002", alt_geom=None),
            _entry("a00003", seen=61.0),
            _entry("a00004", seen=59.0),
        ]
    )
    assert [o.object_id for o in _scan()] == ["a00004"]


def test_fix_time_is_when_the_published_position_was_true():
    multinode = {"multinode": True, "position_source": "multinode_solve"}
    _publish(
        real=[
            _entry("a10001", seen=10.0, position_source="solver_single_node"),
            _entry("a10003", seen=10.0, solve_lat=44.99, solve_lon=9.99, **multinode),
            _entry("a10004", seen=20.0, **multinode),
        ]
    )
    assert [o.state.t for o in _scan()] == [T, T - 10.0, T - 5.0]


def test_arc_entry_has_no_solved_position_and_never_alerts():
    arc = _entry("a20001", position_source="single_node_ellipse_arc")
    # Its public copy, placeable here, is still the real object's.
    _publish(real=[arc], public=[_entry("a20001")])
    assert _scan() == []
    assert _scan(include_synthetic=True) == []


def test_units_are_si_and_plain_floats():
    numpy_entry = _entry(
        "b00002",
        multinode=True,
        solve_lat=np.float64(45.5),
        solve_lon=np.float64(10.5),
        alt_geom=None,
        alt_baro=np.int64(5000),
        gs=np.float32(200.0),
        track=np.float64(450.0),
        seen=np.float64(1.0),
        pos_sigma_m=np.float64(30.0),
        pos_sigma_vel_ms=np.float64(4.0),
    )
    radar = _entry("b00001", gs=100, alt_geom=10000, position_source="solver_adsb_seed")
    _publish(real=[radar, _entry("b00003", position_source="adsb_single_node")], public=[numpy_entry])
    first, second, third = (o.state for o in _scan(include_synthetic=True))
    assert first.speed_ms == pytest.approx(51.4444444444)
    assert (first.alt_m, first.track_deg, first.t, first.pos_sigma_m) == (3048.0, 90.0, T, 2100.0)
    assert (first.vel_sigma_ms, third.pos_sigma_m, third.vel_sigma_ms) == (25.0, None, None)
    assert (second.alt_m, second.track_deg, second.t, second.pos_sigma_m, second.vel_sigma_ms) == (
        1524.0,
        90.0,
        T - 1.0,
        30.0,
        4.0,
    )
    assert second.speed_ms == pytest.approx(102.8888888889)
    numbers = [getattr(s, name) for s in (first, second) for name in ("lat", "lon", "alt_m", "t", "climb_ms")]
    numbers += [first.speed_ms, first.track_deg, first.turn_rate_dps, second.speed_ms, second.track_deg]
    numbers += [second.turn_rate_dps, second.pos_sigma_m, second.vel_sigma_ms]
    assert {type(n) for n in numbers} == {float}


def test_climb_and_turn_sources():
    key = "mn-dark-made-up-key"
    mn = multinode_hex_from_key(key)
    source = AnomalySource()
    for k in range(2):
        calm = {"alt_geom": 10000 + 1000 * k, "track": 90.0 + 10.0 * k, "is_anomalous": False}
        _publish(real=[_entry("c00001", **calm), _entry(mn, multinode=True, **calm)], now=T + 10 * k)
        assert _scan(source, now=T + 10 * k) == []

    state.multinode_tracks[key] = {"vel_up": 12.5, "vel_untrusted": False}
    climbed = {"alt_geom": 12000, "track": 110.0}
    multinode = _entry(mn, multinode=True, solve_lat=44.99, solve_lon=9.99, **climbed)
    _publish(real=[_entry("c00001", **climbed), multinode, _entry("c00003")], now=T + 20)
    tracker, single, solved = (o.state for o in _scan(source, now=T + 20))
    assert tracker.climb_ms == pytest.approx(30.48)
    assert tracker.turn_rate_dps == pytest.approx(1.0)
    assert (single.climb_ms, single.turn_rate_dps) == (0.0, 0.0)
    assert (solved.climb_ms, solved.lat, solved.lon) == (12.5, 44.99, 9.99)

    state.multinode_tracks[key]["vel_untrusted"] = True
    assert _scan(source, now=T + 20)[2].state.climb_ms == pytest.approx(30.48)

    # Measurements in pairs half a second apart, read as they come: a 3 deg/s turn
    # whose two headings in each pair sit 2.5 deg either side of it.
    source = AnomalySource()
    for k in range(10):
        t = 5 * (k // 2) + 0.5 * (k % 2)
        turning = {"alt_geom": 10000 + 50 * t, "track": 92.5 + 3.0 * t - 5.0 * (k % 2)}
        _publish(real=[_entry("c00004", **turning)], now=T + t)
        [paired] = (o.state for o in _scan(source, now=T + t))
    assert (paired.turn_rate_dps, paired.climb_ms) == (pytest.approx(3.0, abs=1e-6), pytest.approx(15.24, abs=1e-6))


def test_one_abrupt_step_is_no_sustained_turn_or_climb():
    # One measurement every 10 s, each read by two frames with the clock's ordinary fractions.
    frames = (0.03, 5.04, 10.02, 15.04, 20.01, 25.04, 30, 35.04)
    # Scans of one object, (frame now, measurement time, steps taken) each, and the step in feet and degrees.
    cases = [
        ([(T + 10 * k, T + 10 * k, k >= 4) for k in range(7)], 8000, 90.0),
        ([(T + f, T + 10 * (i // 2), i >= 4) for i, f in enumerate(frames)], 500, 15.0),
        # A dropout between 5 and 25 s, one step across it and one after.
        ([(T + s, T + s, n) for s, n in ((0, 0), (5, 0), (25, 1), (30, 2))], 500, 15.0),
        # A missed scan at 10 s, the step small enough for the fit's tolerance.
        ([(T + s, T + s, s > 10) for s in (0, 5, 15, 20)], 1000, 30.0),
        # Reversing on every scan.
        ([(T + 5 * k, T + 5 * k, k % 2 == 1) for k in range(7)], 0, 180.0),
        # Two large steps in a row, each within the pair-rate bound.
        ([(T + 5 * k, T + 5 * k, k // 2) for k in range(6)], 820, 25.0),
    ]
    rates = []
    for rows, alt_ft, turn_deg in cases:
        source = AnomalySource()
        for now, measured, steps in rows:
            step = {"alt_geom": 10000 + alt_ft * steps, "track": 90.0 + turn_deg * steps}
            # seen rounded to 0.1 s, as the feed publishes it.
            _publish(real=[_entry("e00001", seen=round(now - measured, 1), **step)], now=now)
            [obj] = _scan(source, now=now)
        rates.append((obj.state.turn_rate_dps, obj.state.climb_ms))
    assert rates == [(0.0, 0.0)] * 6


def test_no_velocity_means_current_position_only():
    _publish(real=[_entry("d00001", gs=None, track=None)])
    [obj] = _scan()
    assert (obj.state.speed_ms, obj.state.track_deg) == (None, None)
