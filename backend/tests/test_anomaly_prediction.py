"""Predicted paths of an anomalous object, checked against hand-computed points."""

from dataclasses import replace
from itertools import pairwise

import pytest

from services import geo
from services.anomaly_prediction import MotionState, PathPoint, predict_path

NOW = 1_800_000_000.0


def _state(**overrides) -> MotionState:
    fields = {"lat": 0.0, "lon": 0.0, "alt_m": 1000.0, "t": NOW, "speed_ms": 100.0, "track_deg": 90.0}
    return MotionState(**(fields | overrides))


def test_straight_line_keeps_the_track_and_lays_out_every_step():
    path = predict_path(_state(), now=NOW, horizon_s=600.0, step_s=60.0)

    assert [p.t for p in path] == [NOW + 60.0 * k for k in range(11)]
    assert all(p.lat == pytest.approx(0.0, abs=1e-9) for p in path)
    # 60 km due east along the equator: degrees(60000 / 6371000).
    assert path[-1].lon == pytest.approx(0.5395929635512383, abs=1e-9)
    # A horizon that is not a whole number of steps still ends on the horizon.
    short = predict_path(_state(), now=NOW, horizon_s=90.0, step_s=60.0)
    assert [p.t for p in short] == [NOW, NOW + 60.0, NOW + 90.0]


def test_turn_follows_the_circle_clockwise_and_counter_clockwise():
    # r = v / w = 100 / radians(1) = 5729.578 m.  A quarter turn ends r*sqrt(2)
    # away at bearing 45, a half turn 2r away at bearing 90.
    clockwise = _state(track_deg=0.0, turn_rate_dps=1.0)
    _, quarter, half = predict_path(clockwise, now=NOW, horizon_s=180.0, step_s=90.0)
    assert (quarter.lat, quarter.lon) == pytest.approx((0.051527325498361656, 0.05152734633543332), abs=1e-9)
    assert (half.lat, half.lon) == pytest.approx((0.0, 0.10305466488819093), abs=1e-9)

    counter_clockwise = _state(track_deg=0.0, turn_rate_dps=-1.0)
    _, quarter, half = predict_path(counter_clockwise, now=NOW, horizon_s=180.0, step_s=90.0)
    assert (quarter.lat, quarter.lon) == pytest.approx((0.051527325498361656, -0.05152734633543332), abs=1e-9)
    assert (half.lat, half.lon) == pytest.approx((0.0, -0.10305466488819093), abs=1e-9)


def test_altitude_climbs_and_a_descent_stops_at_the_ground():
    climbing = _state(lat=45.0, lon=10.0, climb_ms=5.0)
    assert predict_path(climbing, now=NOW, horizon_s=600.0, step_s=60.0)[-1].alt_m == pytest.approx(4000.0, abs=1e-6)

    descending = replace(climbing, climb_ms=-5.0)
    altitudes = [p.alt_m for p in predict_path(descending, now=NOW, horizon_s=600.0, step_s=60.0)]
    assert altitudes == pytest.approx([1000.0, 700.0, 400.0, 100.0] + [0.0] * 7, abs=1e-6)


def test_crossing_the_antimeridian_wraps_longitude_without_a_jump():
    path = predict_path(_state(lon=179.9), now=NOW, horizon_s=600.0, step_s=60.0)

    assert all(-180.0 <= p.lon < 180.0 for p in path)
    # 179.9 + degrees(60000 / 6371000) - 360.
    assert path[-1].lon == pytest.approx(-179.56040703644874, abs=1e-9)
    # Each step is v * step_s = 6 km on the ground, the wrap included.
    steps_km = [geo.haversine_km(a.lat, a.lon, b.lat, b.lon) for a, b in pairwise(path)]
    assert steps_km == pytest.approx([6.0] * 10, abs=1e-6)


def test_a_path_over_the_pole_comes_down_the_far_side():
    northbound = _state(lat=89.9, track_deg=0.0)
    path = predict_path(northbound, now=NOW, horizon_s=600.0, step_s=60.0)
    assert all(-90.0 <= p.lat <= 90.0 for p in path)
    # 0.1 deg up to the pole, the rest of degrees(60000 / 6371000) down the
    # 180 meridian: 180 - 89.9 - 0.5395929635512383.
    assert (path[-1].lat, path[-1].lon) == pytest.approx((89.56040703644875, -180.0), abs=1e-9)

    # NaN and inf fail every comparison, so this also proves each value finite.
    at_pole = _state(lat=90.0, speed_ms=250.0, track_deg=45.0, turn_rate_dps=2.0)
    assert all(
        -90.0 <= p.lat <= 90.0 and -180.0 <= p.lon < 180.0
        for p in predict_path(at_pole, now=NOW, horizon_s=600.0, step_s=10.0)
    )


def test_no_velocity_gives_the_current_position_only():
    # 50 m + 2 m/s * 30 s + 0.5 * 0.5 m/s^2 * (30 s)^2 = 335 m.
    no_speed = _state(lat=45.0, lon=10.0, t=NOW - 30.0, speed_ms=None, pos_sigma_m=50.0, vel_sigma_ms=2.0)
    assert predict_path(no_speed, now=NOW, horizon_s=600.0, step_s=10.0) == [
        PathPoint(t=NOW, lat=45.0, lon=10.0, alt_m=1000.0, sigma_m=335.0)
    ]
    no_track = replace(no_speed, speed_ms=100.0, track_deg=None)
    assert len(predict_path(no_track, now=NOW, horizon_s=600.0, step_s=10.0)) == 1


def test_uncertainty_grows_from_the_fix_time():
    given = _state(pos_sigma_m=50.0, vel_sigma_ms=2.0)
    sigmas = [p.sigma_m for p in predict_path(given, now=NOW, horizon_s=600.0, step_s=10.0)]
    assert all(a < b for a, b in pairwise(sigmas))
    # 50 + 2 * 600 + 0.25 * 600^2.
    assert (sigmas[0], sigmas[-1]) == pytest.approx((50.0, 91250.0), abs=1e-6)

    defaults = _state()
    path = predict_path(defaults, now=NOW, horizon_s=600.0, step_s=10.0)
    # 92.6 + 10 * 600 + 0.25 * 600^2.
    assert (path[0].sigma_m, path[-1].sigma_m) == pytest.approx((92.6, 96092.6), abs=1e-6)

    # A fix 30 s old is 3 km along at now: degrees(3000 / 6371000), 92.6 + 300 + 225 m.
    first = predict_path(_state(t=NOW - 30.0), now=NOW, horizon_s=600.0, step_s=10.0)[0]
    assert (first.t, first.lon) == pytest.approx((NOW, 0.026979648177561915), abs=1e-9)
    assert first.sigma_m == pytest.approx(617.6, abs=1e-6)
