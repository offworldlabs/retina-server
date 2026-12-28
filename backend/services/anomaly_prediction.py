"""Where an anomalous object is likely to be over the next few minutes.

``predict_path`` turns one fix (position, speed, track, climb, turn rate) into
points at ``now``, every ``step_s`` after it, and at ``now + horizon_s``, each
with an uncertainty radius.  Every point is computed in one shot from the fix
time, so a fix 30 s old is already 30 s along at ``now`` and nothing
accumulates from step to step.  The motion is a constant turn at constant speed
and climb: the constant-turn displacement (Bar-Shalom, Li and Kirubarajan, in
the form of https://bassamlab.github.io/ufil-docs/concept/models/constant_turn_rate_velocity.html,
written with the heading clockwise from north and as a sinc so it stays exact
as the turn rate goes to 0) laid onto a sphere with the destination-point
formula of https://www.movable-type.co.uk/scripts/latlong.html.  Longitude
comes back in [-180, 180), latitude stays in [-90, 90] over a pole, altitude
never goes below 0.

What the track data holds.  A published entry (the multinode entries in
services/aircraft_feed.py, the tracker entries in services/track_gates.py) has
lat/lon in degrees, alt_baro/alt_geom in feet, gs in knots, track in degrees
and seen in seconds; a multinode solve also has pos_sigma_m and
pos_sigma_vel_ms.  The feed has no vertical rate and no turn rate.  The solver
keeps vel_up (m/s) in state.multinode_tracks without publishing it, and a turn
rate exists only inside the tracker's anomaly check.  So climb and turn come
from what the caller can reach (the solver's vel_up, or the object's own
successive fixes), else 0: constant velocity is the floor.

Where the prediction is weakest:
- an object is flagged anomalous precisely because it turns, accelerates or
  jumps abruptly, which a constant-turn, constant-climb model cannot foresee;
  the radius grows quadratically to cover that, with a planning value for the
  acceleration;
- a track with no velocity (gs or track absent, e.g. an untrusted solve
  velocity removed from the feed) gets no prediction, only its current
  position;
- a tracker entry with gs 0 looks the same as a hovering object;
- the sphere (R = 6371 km) is off by up to about 0.5% of the distance travelled
  against the ellipsoid (the Movable Type page's own bound).

The radius is ``sigma0 + sigma_v * |dt| + 0.5 * a * dt**2`` over the time
since the fix: it starts from the fix's own radius (a solve's pos_sigma_m is a
68% radius) and grows like the kinematic bound of a constant velocity error
plus a constant unmodelled acceleration; it is not a strict worst case.
sigma0 is the fix's pos_sigma_m and sigma_v its vel_sigma_ms.  When the caller
gives none they default to 92.6 m and 10 m/s, the ADS-B NACp and NACv ceilings
of 14 CFR 91.227(c) for a transponder fix
(https://www.ecfr.gov/current/title-14/chapter-I/subchapter-F/part-91/subpart-C/section-91.227);
the alert source gives radar positions a sigma of their own.  a = 0.5 m/s^2 is
a chosen planning value, not taken from a source.  With the defaults that is
about 96 km after 10 minutes, 90 km of it from a.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from services import geo

# A transponder fix, 14 CFR 91.227(c): NACp below 0.05 nmi.  Used when the
# caller gives no sigma.
DEFAULT_POS_SIGMA_M = 92.6
# A transponder fix, 14 CFR 91.227(c): NACv below 10 m/s.  Used when the
# caller gives no sigma.
DEFAULT_VEL_SIGMA_MS = 10.0
# Unmodelled manoeuvre: a chosen planning value, no source.
MANOEUVRE_ACCEL_MS2 = 0.5

_EARTH_RADIUS_M = geo.R_EARTH_KM * 1000.0
# Below this |x| sin(x)/x is taken from its series, 1 - x^2/6.
_SINC_SERIES_BELOW = 1e-4
# Float slack when laying out the step times, in steps and in seconds.
_TIME_SLACK = 1e-9


@dataclass(frozen=True)
class MotionState:
    """A fix and the motion read at it.

    t is the fix time in epoch seconds, track_deg is clockwise from true north
    and turn_rate_dps is positive clockwise (track increasing).  speed_ms or
    track_deg None means no velocity.
    """

    lat: float
    lon: float
    alt_m: float
    t: float
    speed_ms: float | None
    track_deg: float | None
    climb_ms: float = 0.0
    turn_rate_dps: float = 0.0
    pos_sigma_m: float | None = None
    vel_sigma_ms: float | None = None


@dataclass(frozen=True)
class PathPoint:
    """A predicted position at epoch time t, sigma_m its uncertainty radius in metres."""

    t: float
    lat: float
    lon: float
    alt_m: float
    sigma_m: float


def predict_path(state: MotionState, *, now: float, horizon_s: float, step_s: float) -> list[PathPoint]:
    """The object's path from ``now`` to ``now + horizon_s``, one point per ``step_s``.

    Raises ValueError when step_s is not positive, horizon_s is negative, or
    any of the three is not finite.  A state without a finite speed and track
    gives one point at ``now``: its last position, not a prediction.
    """
    for name, value in (("now", now), ("horizon_s", horizon_s), ("step_s", step_s)):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
    if step_s <= 0:
        raise ValueError("step_s must be positive")
    if horizon_s < 0:
        raise ValueError("horizon_s must not be negative")

    speed, track = state.speed_ms, state.track_deg
    if speed is None or track is None or not (math.isfinite(speed) and math.isfinite(track)):
        return [
            PathPoint(
                t=float(now),
                lat=float(state.lat),
                lon=float(state.lon),
                alt_m=float(max(state.alt_m, 0.0)),
                sigma_m=_radius_m(state, now - state.t),
            )
        ]

    heading = math.radians(track)
    turn = math.radians(state.turn_rate_dps)
    path = []
    for t in _step_times(now, horizon_s, step_s):
        dt = t - state.t
        half_turn = 0.5 * turn * dt
        along = speed * dt * _sinc(half_turn)
        d_north = along * math.cos(heading + half_turn)
        d_east = along * math.sin(heading + half_turn)
        lat, lon = _destination(state.lat, state.lon, math.hypot(d_north, d_east), math.atan2(d_east, d_north))
        path.append(
            PathPoint(
                t=float(t),
                lat=float(lat),
                lon=float(lon),
                alt_m=float(max(state.alt_m + state.climb_ms * dt, 0.0)),
                sigma_m=_radius_m(state, dt),
            )
        )
    return path


def _step_times(now: float, horizon_s: float, step_s: float) -> list[float]:
    count = math.floor(horizon_s / step_s + _TIME_SLACK)
    times = [now + k * step_s for k in range(count + 1)]
    if horizon_s - count * step_s > _TIME_SLACK:
        times.append(now + horizon_s)
    return times


def _sinc(x: float) -> float:
    if abs(x) < _SINC_SERIES_BELOW:
        return 1.0 - x * x / 6.0
    return math.sin(x) / x


def _destination(lat_deg: float, lon_deg: float, distance_m: float, bearing_rad: float) -> tuple[float, float]:
    """Great-circle destination; cos(lat) only ever multiplies, so a pole stays finite."""
    phi1 = math.radians(lat_deg)
    delta = distance_m / _EARTH_RADIUS_M
    sin_phi2 = math.sin(phi1) * math.cos(delta) + math.cos(phi1) * math.sin(delta) * math.cos(bearing_rad)
    phi2 = math.asin(min(1.0, max(-1.0, sin_phi2)))
    lam2 = math.radians(lon_deg) + math.atan2(
        math.sin(bearing_rad) * math.sin(delta) * math.cos(phi1),
        math.cos(delta) - math.sin(phi1) * math.sin(phi2),
    )
    return math.degrees(phi2), _normalise_lon(math.degrees(lam2))


def _normalise_lon(lon: float) -> float:
    lon = ((lon + 540.0) % 360.0) - 180.0
    # x % 360.0 is 360.0 for a tiny negative x; that 180.0 belongs to -180.
    return lon - 360.0 if lon >= 180.0 else lon


def _radius_m(state: MotionState, dt: float) -> float:
    sigma0 = DEFAULT_POS_SIGMA_M if state.pos_sigma_m is None else state.pos_sigma_m
    sigma_v = DEFAULT_VEL_SIGMA_MS if state.vel_sigma_ms is None else state.vel_sigma_ms
    age = abs(dt)
    return float(sigma0 + sigma_v * age + 0.5 * MANOEUVRE_ACCEL_MS2 * age * age)
