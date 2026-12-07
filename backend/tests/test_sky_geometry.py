"""Look angles and the 50 km cell grid, against closed forms and literal cells."""

import pytest

from services.geo import haversine_km
from services.sky_geometry import cell_centre, cell_of, cell_reach_km, fetch_radius_nm, look


def test_overhead_aircraft_is_at_the_zenith():
    az, el, rng = look(35.0, -150.0, 35.0, -150.0, 11000.0)
    assert 0.0 <= az < 360.0
    assert el == pytest.approx(90.0, abs=1e-6)
    assert rng == pytest.approx(11000.0, abs=1e-3)


def test_due_east_at_the_equator_matches_the_closed_form():
    # (a+h)*sin(0.5 deg) east, (a+h)*cos(0.5 deg) - a up, a = 6378137 m, h = 11000 m
    az, el, rng = look(0.0, 0.0, 0.0, 0.5, 11000.0)
    assert az == pytest.approx(90.0, abs=1e-6)
    assert el == pytest.approx(10.91981112615766, abs=1e-6)
    assert rng == pytest.approx(56783.188667051334, abs=1e-3)


def test_aircraft_four_degrees_away_is_below_the_horizon():
    # same closed form at 4 deg: up = -4563.6 m, east = 445683.7 m
    _, el, rng = look(0.0, 0.0, 0.0, 4.0, 11000.0)
    assert el == pytest.approx(-0.5866646066658039, abs=1e-6)
    assert rng == pytest.approx(445707.03155002336, abs=1e-3)


def test_azimuth_stays_below_360():
    assert look(0.0, 0.0, 0.0, -0.5, 11000.0)[0] == pytest.approx(270.0, abs=1e-6)
    # east comes out as -1e-26 m here, which would round the azimuth up to exactly 360.0
    az = look(-30.0, -90.0, -29.5, -90.0, 0.0)[0]
    assert 0.0 <= az < 360.0
    assert az == pytest.approx(0.0, abs=1e-6)


def test_points_across_the_antimeridian_share_or_neighbour_cells():
    assert cell_of(30.0, 180.0) == cell_of(30.0, -180.0) == (266, 0)
    east, west = cell_of(30.0, 179.9995), cell_of(30.0, -179.9995)  # about 100 m apart
    assert (east, west) == ((266, 693), (266, 0))
    assert haversine_km(*cell_centre(east), *cell_centre(west)) <= 60.0


def test_polar_cells_collapse_to_few_columns():
    assert [cell_of(89.9, lon) for lon in (-170.0, 0.0, 170.0)] == [(400, 0)] * 3
    assert [cell_of(-89.9, lon) for lon in (-170.0, 0.0, 170.0)] == [(0, 0), (0, 1), (0, 2)]
    assert cell_of(90.0, 0.0) == (400, 0)
    assert cell_centre((400, 0)) == (89.9322, 0.0)


def test_fetch_radius_covers_every_point_of_the_cell():
    # (sample point, its cell, latitude and longitude half-window sampled around the centre)
    for point, cell, dlat, dlon in [
        ((45.0, -35.0), (300, 227), 0.5, 0.8),
        ((0.0, -30.0), (200, 333), 0.5, 0.6),
        ((89.9, 0.0), (400, 0), 0.2, 180.0),
    ]:
        assert cell_of(*point) == cell
        clat, clon = cell_centre(cell)
        samples = [
            (min(clat + i * dlat / 40, 90.0), clon + j * dlon / 40) for i in range(-40, 41) for j in range(-40, 41)
        ]
        dists = [haversine_km(clat, clon, *p) for p in samples if cell_of(*p) == cell]
        reach = cell_reach_km(cell)
        assert reach - 3.0 <= max(dists) <= reach + 1e-6
        assert fetch_radius_nm(cell, 5000.0) == 250
    assert fetch_radius_nm((300, 227), 100.0) == 74
