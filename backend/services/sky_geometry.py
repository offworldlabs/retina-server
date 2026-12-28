"""Look angles to an aircraft, and the cell grid one upstream fetch is shared across.

``look`` works on the WGS84 ellipsoid (services.geo is spherical and has no
elevation).  The grid cuts the globe into cells about 50 km on a side, so one
fetch at a cell's centre covers every point inside the cell.  Everything here
takes and returns plain floats and ints, degrees at the edge and radians inside.
"""

import math

from services.geo import KM_PER_DEG_LAT, R_EARTH_KM, haversine_km

SKY_CELL_KM = 50.0

# (row, col): row counts up from the south pole, col east from longitude -180.
Cell = tuple[int, int]

_WGS84_A_M = 6378137.0
_WGS84_E2 = (1.0 / 298.257223563) * (2.0 - 1.0 / 298.257223563)

_ROW_DEG = SKY_CELL_KM / KM_PER_DEG_LAT
_NROWS = math.ceil(180.0 / _ROW_DEG)
_KM_PER_NM = 1.852
_MAX_RADIUS_NM = 250


def _ecef_m(lat: float, lon: float, height_m: float) -> tuple[float, float, float]:
    sin_lat = math.sin(math.radians(lat))
    cos_lat = math.cos(math.radians(lat))
    prime_vertical = _WGS84_A_M / math.sqrt(1.0 - _WGS84_E2 * sin_lat * sin_lat)
    radial = (prime_vertical + height_m) * cos_lat
    lon_rad = math.radians(lon)
    return (
        radial * math.cos(lon_rad),
        radial * math.sin(lon_rad),
        (prime_vertical * (1.0 - _WGS84_E2) + height_m) * sin_lat,
    )


def look(obs_lat: float, obs_lon: float, lat: float, lon: float, alt_m: float) -> tuple[float, float, float]:
    """(azimuth_deg, elevation_deg, range_m) from a point on the ellipsoid to an aircraft.

    Azimuth is clockwise from true north in [0, 360); elevation is negative below
    the local horizon; range is the straight-line slant distance.  No refraction.
    """
    ox, oy, oz = _ecef_m(obs_lat, obs_lon, 0.0)
    tx, ty, tz = _ecef_m(lat, lon, alt_m)
    dx, dy, dz = tx - ox, ty - oy, tz - oz
    sin_lat, cos_lat = math.sin(math.radians(obs_lat)), math.cos(math.radians(obs_lat))
    sin_lon, cos_lon = math.sin(math.radians(obs_lon)), math.cos(math.radians(obs_lon))
    east = -sin_lon * dx + cos_lon * dy
    north = -sin_lat * cos_lon * dx - sin_lat * sin_lon * dy + cos_lat * dz
    up = cos_lat * cos_lon * dx + cos_lat * sin_lon * dy + sin_lat * dz
    azimuth = math.degrees(math.atan2(east, north)) % 360.0
    if azimuth >= 360.0:  # a tiny negative angle rounds up to exactly 360.0
        azimuth = 0.0
    return azimuth, math.degrees(math.atan2(up, math.hypot(east, north))), math.hypot(east, north, up)


def _row_bounds(row: int) -> tuple[float, float]:
    south = -90.0 + row * _ROW_DEG
    return south, min(90.0, south + _ROW_DEG)  # the last row is a partial one


def _ncols(row: int) -> int:
    south, north = _row_bounds(row)
    circumference_km = 2.0 * math.pi * R_EARTH_KM * math.cos(math.radians((south + north) / 2.0))
    return max(1, math.floor(circumference_km / SKY_CELL_KM))


def cell_of(lat: float, lon: float) -> Cell:
    """The cell holding a point; longitudes -180 and 180 are the same cell."""
    row = min(max(math.floor((lat + 90.0) / _ROW_DEG), 0), _NROWS - 1)
    ncols = _ncols(row)
    col = math.floor(((lon + 180.0) % 360.0) / (360.0 / ncols))
    return row, min(col, ncols - 1)


def cell_centre(cell: Cell) -> tuple[float, float]:
    """(lat, lon) of the cell centre, rounded to 4 decimals: the point queried upstream."""
    row, col = cell
    south, north = _row_bounds(row)
    return round((south + north) / 2.0, 4), round(-180.0 + (col + 0.5) * (360.0 / _ncols(row)), 4)


def cell_reach_km(cell: Cell) -> float:
    """Largest great-circle distance from the cell centre to anywhere in the cell."""
    row, col = cell
    south, north = _row_bounds(row)
    ncols = _ncols(row)
    west = -180.0 + col * (360.0 / ncols)
    east = west + 360.0 / ncols
    centre_lat, centre_lon = cell_centre(cell)
    points = [(lat, lon) for lat in (south, north) for lon in (west, east)]
    points += [(south, centre_lon), (north, centre_lon), (centre_lat, west), (centre_lat, east)]
    if ncols == 1:  # a ring around the pole: its far side is the meridian opposite the centre
        points += [(south, centre_lon + 180.0), (north, centre_lon + 180.0)]
    return max(haversine_km(centre_lat, centre_lon, lat, lon) for lat, lon in points)


def fetch_radius_nm(cell: Cell, range_km: float) -> int:
    """Upstream radius, in nautical miles, for a query at the cell centre.

    An aircraft within ``range_km`` of any point of the cell is within reach +
    ``range_km`` of the centre.  Capped at what the upstream accepts.
    """
    return min(_MAX_RADIUS_NM, math.ceil((cell_reach_km(cell) + range_km) / _KM_PER_NM))
