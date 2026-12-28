"""Where to look in the sky for a predicted path, seen from a point on the ground.

Geometry: the WGS84 ellipsoid.  The observer and each path point are converted
geodetic -> ECEF, and the difference (target minus observer) is rotated into the
observer's local east-north-up frame.  Azimuth (clockwise from true north),
elevation and slant range come from that vector, so the line of sight is straight
and the range is the chord, not a distance along the ground.  Straight up or down
the azimuth is undefined and is reported as 0.

Sources: the WGS84 defining constants as published by NGA (NIMA TR8350.2); the
conversions from the ESA Navipedia pages "Ellipsoidal and Cartesian Coordinates
Conversion" and "Transformations between ECEF and ENU coordinates"; the
azimuth/elevation/range step as pymap3d's enu2aer computes it.

The observer height defaults to 0 m because the server holds no ground elevation.
Terrain, buildings, weather and haze, daylight or darkness, and atmospheric
refraction are not modelled.  "Visible" means above the elevation floor and within
the range, so worth looking, not that the object will be seen.  Both thresholds
come from the caller's configuration, not from this module.
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

# WGS84: semi-major axis (m), flattening, first eccentricity squared.
A = 6378137.0
F = 1 / 298.257223563
E2 = F * (2 - F)

# A target closer than this to the observer's vertical (m) is straight up or down.
_VERTICAL_M = 1e-3

_COMPASS_WORDS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


class _Positioned(Protocol):
    """What sighting reads from a path point; anomaly_prediction.PathPoint has it."""

    @property
    def t(self) -> float: ...
    @property
    def lat(self) -> float: ...
    @property
    def lon(self) -> float: ...
    @property
    def alt_m(self) -> float: ...


@dataclass(frozen=True)
class LookStep:
    """Where one path point is in the observer's sky, at the point's time."""

    t: float
    az_deg: float
    el_deg: float
    range_m: float
    visible: bool


@dataclass(frozen=True)
class Sighting:
    """Every step in path order, the earliest visible one and the highest visible one."""

    steps: list[LookStep]
    first_visible: LookStep | None
    best: LookStep | None


def _ecef(lat_deg: float, lon_deg: float, alt_m: float) -> tuple[float, float, float]:
    phi = math.radians(lat_deg)
    lam = math.radians(lon_deg)
    sin_phi = math.sin(phi)
    cos_phi = math.cos(phi)
    n = A / math.sqrt(1.0 - E2 * sin_phi * sin_phi)
    return (
        (n + alt_m) * cos_phi * math.cos(lam),
        (n + alt_m) * cos_phi * math.sin(lam),
        ((1.0 - E2) * n + alt_m) * sin_phi,
    )


def look_angles(
    obs_lat: float, obs_lon: float, obs_alt_m: float, lat: float, lon: float, alt_m: float
) -> tuple[float, float, float]:
    """(azimuth in [0, 360), elevation, slant range in m) of a point seen from the observer.

    Heights are above the ellipsoid.  The azimuth is 0.0 when the point is
    straight above or below the observer.
    """
    ox, oy, oz = _ecef(obs_lat, obs_lon, obs_alt_m)
    tx, ty, tz = _ecef(lat, lon, alt_m)
    dx, dy, dz = tx - ox, ty - oy, tz - oz
    phi = math.radians(obs_lat)
    lam = math.radians(obs_lon)
    sin_phi, cos_phi = math.sin(phi), math.cos(phi)
    sin_lam, cos_lam = math.sin(lam), math.cos(lam)
    east = -sin_lam * dx + cos_lam * dy
    north = -cos_lam * sin_phi * dx - sin_lam * sin_phi * dy + cos_phi * dz
    up = cos_lam * cos_phi * dx + sin_lam * cos_phi * dy + sin_phi * dz
    horiz = math.hypot(east, north)
    el = math.degrees(math.atan2(up, horiz))
    slant = math.hypot(east, north, up)
    if horiz < _VERTICAL_M:
        return 0.0, el, slant
    az = math.degrees(math.atan2(east, north)) % 360.0
    # A tiny negative angle wraps to exactly 360.0 in floating point.
    return (0.0 if az >= 360.0 else az), el, slant


def compass_word(az_deg: float) -> str:
    """The 8-point compass word for an azimuth: 45° sectors centred on N, NE, ...

    Each sector includes its lower edge and excludes its upper one, so 22.5 is NE
    and 337.5 is N.
    """
    if not math.isfinite(az_deg):
        raise ValueError("azimuth must be a finite number")
    return _COMPASS_WORDS[math.floor(((az_deg % 360.0) + 22.5) / 45.0) % 8]


def sighting(
    path: Iterable[_Positioned],
    obs_lat: float,
    obs_lon: float,
    *,
    obs_alt_m: float = 0.0,
    min_elevation_deg: float,
    max_range_m: float,
) -> Sighting:
    """Where each path point is in the observer's sky, and which steps are worth looking at.

    A step is visible when its elevation is at least ``min_elevation_deg`` and
    its slant range at most ``max_range_m``.  ``best`` is the visible step with
    the highest elevation, the earliest of equals.
    """
    steps: list[LookStep] = []
    first_visible: LookStep | None = None
    best: LookStep | None = None
    for point in path:
        az, el, slant = look_angles(obs_lat, obs_lon, obs_alt_m, point.lat, point.lon, point.alt_m)
        visible = bool(el >= min_elevation_deg and slant <= max_range_m)
        step = LookStep(t=float(point.t), az_deg=az, el_deg=el, range_m=slant, visible=visible)
        steps.append(step)
        if visible:
            if first_visible is None:
                first_visible = step
            if best is None or el > best.el_deg:
                best = step
    return Sighting(steps=steps, first_visible=first_visible, best=best)
