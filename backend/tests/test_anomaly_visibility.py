"""services/anomaly_visibility.py: where to look for a predicted path.

Expected values were worked out apart from the module: the equator cases by plane
geometry on the circle of radius A, the off-equator one from the ellipse's reduced
latitude.
"""

import math
from types import SimpleNamespace

import pytest

from services.anomaly_visibility import Sighting, compass_word, look_angles, sighting


def _on_equator(t, lon, alt_m):
    return SimpleNamespace(t=t, lat=0.0, lon=lon, alt_m=alt_m, sigma_m=50.0)


def test_a_target_straight_overhead_is_at_ninety_degrees_with_azimuth_zero():
    az, el, slant = look_angles(45.0, 10.0, 0.0, 45.0, 10.0, 10000.0)
    assert az == 0.0
    assert el == pytest.approx(90.0, abs=1e-9)
    assert slant == pytest.approx(10000.0, abs=1e-6)


def test_a_target_on_the_geometric_horizon_is_at_zero_elevation():
    # Height at which the point one degree east sits on the tangent plane: A / cos(1°) - A.
    az, el, slant = look_angles(0.0, 0.0, 0.0, 0.0, 1.0, 971.5691329851054)
    assert az == pytest.approx(90.0, abs=1e-9)
    assert el == pytest.approx(0.0, abs=1e-9)
    assert slant == pytest.approx(111330.79545606693, abs=1e-6)  # A * tan(1°)


def test_targets_behind_the_curve_of_the_earth_are_below_the_horizon_and_not_visible():
    half_way_up = _on_equator(0.0, 1.0, 485.7845664925527)
    airliner_400_km_off = _on_equator(10.0, 3.6, 10000.0)
    result = sighting([half_way_up, airliner_400_km_off], 0.0, 0.0, min_elevation_deg=0.0, max_range_m=1.0e7)
    assert [s.el_deg for s in result.steps] == pytest.approx([-0.249985720061479, -0.3721723980127122], abs=1e-9)
    assert [s.visible for s in result.steps] == [False, False]


def test_the_cardinal_points_have_azimuths_0_90_180_270():
    north_az, north_el, _ = look_angles(0.0, 0.0, 0.0, 0.1, 0.0, 5000.0)
    assert north_az == pytest.approx(0.0, abs=1e-9)
    assert north_el == pytest.approx(24.27326597932056, abs=1e-9)  # 24.1292 on a sphere of radius A
    assert look_angles(0.0, 0.0, 0.0, 0.0, 0.1, 5000.0)[0] == pytest.approx(90.0, abs=1e-9)
    assert look_angles(0.0, 0.0, 0.0, -0.1, 0.0, 5000.0)[0] == pytest.approx(180.0, abs=1e-9)
    assert look_angles(0.0, 0.0, 0.0, 0.0, -0.1, 5000.0)[0] == pytest.approx(270.0, abs=1e-9)


def test_compass_words_change_at_the_half_open_sector_edges():
    centres = [compass_word(az) for az in (0.0, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0)]
    assert centres == ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    edges = [compass_word(az) for az in (22.5, 22.4999, 337.5, 337.4999, 360.0, -45.0)]
    assert edges == ["NE", "N", "N", "NW", "N", "NW"]
    for bad in (math.nan, math.inf):
        with pytest.raises(ValueError):
            compass_word(bad)


def test_sighting_marks_the_visible_steps_and_picks_the_first_and_the_highest():
    path = [
        _on_equator(0.0, 0.3, 12000.0),  # 19.6° up but 35.5 km away
        _on_equator(10.0, 0.15, 500.0),  # 16.7 km away but only 1.6° up
        _on_equator(20.0, 0.1, 2000.0),
        _on_equator(30.0, 0.05, 5000.0),
        _on_equator(40.0, 0.02, 1000.0),
    ]
    result = sighting(path, 0.0, 0.0, min_elevation_deg=3.0, max_range_m=20000.0)
    assert [s.t for s in result.steps] == [0.0, 10.0, 20.0, 30.0, 40.0]
    assert [s.visible for s in result.steps] == [False, False, True, True, True]
    assert result.steps[0].range_m == pytest.approx(35515.88916117828, abs=1e-6)  # the chord
    first, best = result.first_visible, result.best
    assert first is not None and best is not None
    assert (first.t, first.az_deg, first.el_deg) == pytest.approx((20.0, 90.0, 10.13370730029096), abs=1e-9)
    assert (best.t, best.az_deg, best.el_deg) == pytest.approx((30.0, 90.0, 41.897673830967946), abs=1e-9)

    nothing = sighting(path[:2], 0.0, 0.0, min_elevation_deg=3.0, max_range_m=20000.0)
    assert len(nothing.steps) == 2
    assert (nothing.first_visible, nothing.best) == (None, None)
    assert sighting([], 0.0, 0.0, min_elevation_deg=3.0, max_range_m=20000.0) == Sighting([], None, None)
