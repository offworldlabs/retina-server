"""What a node on probation should hear in one frame, and which of its detections agree.

The question services/known_claiming.py's path 2 asks, with nothing written
anywhere: the same ADS-B records, visibility gate, dead reckoning, age-scaled
gates and one-to-one assignment. Two things differ, because here the node is
the one being judged:

- the frame's own `adsb` and `adsb_hex` are never read, so a node cannot vouch
  for itself;
- an aim nobody declared is not assumed. Claiming takes such an antenna to look
  broadside to the baseline; held against a node that looks elsewhere, that
  would read as a wrong position. services/performance_data.py counts
  opportunities by the same rule.

What coincidence alone matches is measured in the same frame by a decoy: every
prediction again with its Doppler mirrored. Clutter and other traffic thin out
with |Doppler| and with delay, alike on both sides of zero, so at the same delay
and the same |Doppler| the decoy meets as many of them as the aircraft does.
"""

import dataclasses
import math
from typing import NamedTuple

import numpy as np
from retina_analytics.association import NodeGeometry
from retina_analytics.constants import C_KM_US, R_EARTH, haversine_km
from scipy.optimize import linear_sum_assignment

from core import state
from services.known_claiming import (
    _GATE_INFEASIBLE,
    KNOWN_CLAIM_DELAY_GATE_US,
    KNOWN_CLAIM_DOPPLER_GATE_HZ,
    _claim_visibility_geo,
    visible_candidates,
)
from services.node_config import position_status

# Measured minus predicted delay is also looked at this far out, well past the
# gate: a receiver declared 5 km off moves an echo by up to 33 us.
WIDE_WINDOW_US = 100.0
WIDE_BIN_US = 1.0


class Error(NamedTuple):
    """Measured minus predicted."""

    delay_us: float
    doppler_hz: float


class Look(NamedTuple):
    """One aircraft the node should hear in this frame."""

    hex: str
    # Of the detection assigned to it, and to its decoy.
    match: Error | None
    chance: Error | None
    # Bit n is set when a detection at a fitting Doppler lies in bin n of the
    # wide window, around the aircraft and around its decoy.
    wide: int
    wide_chance: int


def looks(node_id: str, frame: dict) -> list[Look]:
    """The aircraft this node should hear at the frame's own time, with or without a detection."""
    geo = _geometry(node_id)
    if geo is None:
        return []
    states = state._adsb_for_seeding((geo.rx_lat, geo.rx_lon))
    candidates, _, _ = visible_candidates(
        geo, states, state.node_world(node_id), int(frame.get("timestamp", 0)) / 1000.0
    )
    hearable = [c for c in candidates if _is_hearable(geo, *c[1:])]
    if not hearable:
        return []

    delay = np.array([c[2] for c in hearable])[:, None]
    doppler = np.array([c[3] for c in hearable])[:, None]
    scale = np.array([c[4] for c in hearable])[:, None]
    delays = np.asarray(frame.get("delay") or [], dtype=float)
    dopplers = np.asarray(frame.get("doppler") or [], dtype=float)
    heard = min(delays.size, dopplers.size)

    delay_err = delays[:heard] - delay
    real = _compare(delay_err, dopplers[:heard] - doppler, scale)
    decoy = _compare(delay_err, dopplers[:heard] + doppler, scale)
    return [
        Look(c[0], match, chance, wide, wide_chance)
        for c, (match, wide), (chance, wide_chance) in zip(hearable, real, decoy, strict=True)
    ]


def _geometry(node_id: str) -> NodeGeometry | None:
    """The node's declared geometry as this comparison sees it, or None without both positions."""
    geo = state.node_associator.node_geometries.get(node_id)
    config = state.node_associator.node_configs.get(node_id, {})
    if geo is None or position_status(config) != "positioned":
        return None
    geo = _claim_visibility_geo(geo)
    if config.get("beam_azimuth_deg") is None or config.get("beam_width_deg") is None:
        geo = dataclasses.replace(geo, beam_width_deg=360.0, fov=None)
    return geo


def _is_hearable(
    geo: NodeGeometry, st: dict, delay_us: float, doppler_hz: float, scale: float, lat: float, lon: float
) -> bool:
    """Airborne, over the horizon, inside the delay window and clear of zero Doppler."""
    altitude_km = st.get("alt_m", 0.0) / 1000.0
    horizon_km = geo.rx_alt_km + haversine_km(geo.rx_lat, geo.rx_lon, lat, lon) ** 2 / (2 * R_EARTH)
    return (
        altitude_km > max(horizon_km, 0.0)
        and 0.0 < delay_us < geo.max_range_km / C_KM_US
        # The whole gate on one side of zero: a radar reports nothing in its
        # clutter notch there, and the mirrored gate must not overlap this one.
        and math.fabs(doppler_hz) > KNOWN_CLAIM_DOPPLER_GATE_HZ * scale
    )


def _compare(delay_err: np.ndarray, doppler_err: np.ndarray, scale: np.ndarray) -> list[tuple[Error | None, int]]:
    """Per prediction (row) the error of the one detection (column) assigned to it, and its wide-window bins."""
    delay_off = np.abs(delay_err) / (KNOWN_CLAIM_DELAY_GATE_US * scale)
    doppler_off = np.abs(doppler_err) / (KNOWN_CLAIM_DOPPLER_GATE_HZ * scale)
    matches: list[Error | None] = [None] * len(scale)
    wide = [0] * len(scale)

    for row, col in zip(*np.nonzero((doppler_off <= 1.0) & (np.abs(delay_err) < WIDE_WINDOW_US)), strict=True):
        wide[row] |= 1 << int((delay_err[row, col] + WIDE_WINDOW_US) // WIDE_BIN_US)

    fits = (delay_off <= 1.0) & (doppler_off <= 1.0)
    # Only what is inside some gate goes to the solver; the rest cannot be assigned.
    rows, cols = np.flatnonzero(fits.any(axis=1)), np.flatnonzero(fits.any(axis=0))
    if rows.size:
        cost = np.where(fits, delay_off + doppler_off, _GATE_INFEASIBLE)[np.ix_(rows, cols)]
        for r, c in zip(*linear_sum_assignment(cost), strict=True):
            if cost[r, c] < _GATE_INFEASIBLE:
                row, col = rows[r], cols[c]
                matches[row] = Error(float(delay_err[row, col]), float(doppler_err[row, col]))
    return list(zip(matches, wide, strict=True))
