"""Anomalous objects worth an alert, each with the best motion state on hand.

Trigger: an object is flagged (``is_anomalous``, by ``hex``) in the real-only
published frame, the feed the live map serves; that makes it "real".  Asked
for synthetic objects too (ANOMALY_ALERTS_INCLUDE_SYNTHETIC, for a box running
the simulator), two kinds of entry of the full public frame are "synthetic":
one flagged there and not flagged in the real-only frame, with its own types;
and one the simulator flags itself.  The synthetic fleet sets no
``is_anomalous`` on what it publishes: its flag is
``ground_truth_meta[key]["is_anomalous"]``, keyed by the ground-truth object,
and a published entry names that object by the first of its
``ground_truth_hex``, ``hex`` and ``adsb_hex`` that is a ground-truth key.
Such an entry alerts with the type ``anomaly_event`` when that is a lower_snake
name, else "unspecified", unless its ``hex`` or that key is anywhere in the
real-only frame, flagged or not: a simulator flag can name a live-mirrored
hex, and a real object never alerts on one.  Both frames are privacy-redacted,
so an alerting object is one the public map already shows and a private
node's object never alerts; the unredacted frame is never read.
``anomaly_hexes`` and ``anomaly_log`` are never triggers, ground truth is never
one without a published entry, and without the setting it is not read at all.

One physical object is one alert.  A flagged entry's identity is the ground-truth
key its simulator flag matched, else its ``adsb_hex`` when that is a transponder
hex, else its own ``hex``.  The flagged entries of one identity are one object:
the entry whose own hex is the identity (else the freshest) is it, with its id,
fix and motion, the union of the copies' types, and "real" if any copy is.  The
identity's last id is kept for as long as the watcher keeps an episode open
(episode_gap_s()) and named as ``predecessor_id`` when another entry takes over,
so the episode follows the switch.  The motion history is per entry hex, so a
switch may give one straight-and-level prediction until the new id's own fixes
fill.

Anomaly types today: supersonic, sustained_orbit, position_mismatch,
instant_acceleration, instant_direction_change, altitude_jump,
anomalous_acceleration, identity_swap, long_hover; from the simulator, its
event names (hijack, spoof, orbit, altitude_jump, id_swap).  A flag with no
type is "unspecified".

A fix older than MAX_FIX_AGE_S is not used: a 250 m/s object covers 15 km in a
minute, about as far as the visibility range, so an older fix would point the
user at the wrong part of the sky.

A single-node arc entry (``position_source`` "single_node_ellipse_arc") never
alerts and is not kept in the history: its ``lat`` / ``lon`` is the arc's
boresight crossing, a fixed point on the delay locus and not an estimate of
where the aircraft is, so it is no solved position.  Its flag still makes the
hex real, so its public copy never alerts as synthetic.

Motion: the ``lat`` / ``lon`` of an ADS-B entry or another tracker entry are
already dead-reckoned to the frame's ``now``, so that is their fix time.  A
multinode entry is placed at its solve-epoch position (``solve_lat`` /
``solve_lon``, the one ``pos_sigma_m`` describes), true at the frame's ``now``
minus ``seen``; a multinode entry without one was moved on from there by up to
MN_DR_CAP_S.  Staleness, and which copy of a hex wins, go by the data's age,
``seen``, for every entry.  Speed and track come from ``gs`` and ``track``.

The feed carries no climb or turn rate.  Climb is the solver's ``vel_up`` for a
multinode entry whose velocity is trusted.  Otherwise climb and turn rate come
from the object's own published fixes of the last HISTORY_WINDOW_S, and only
when the rate is sustained; else they are 0.  A fix is kept only when its data
time is at least MIN_FIX_SPACING_S after the newest kept one's: a measurement
published again is kept once, and no rate is taken over a fraction of a second
however often the source is scanned.  Altitude and track are each fitted over
the newest run of fixes in which no two neighbours are more than MAX_FIT_GAP_S
apart and none moved faster than MAX_CLIMB_MS or MAX_TURN_RATE_DPS from the one
before; a dropout or a jump ends the run.  The run needs at least MIN_FIT_FIXES
fixes over MIN_FIT_SPAN_S, its least-squares line must fit them within
CLIMB_FIT_RMS_MAX_M (altitude) or TURN_FIT_RMS_MAX_DEG (track), and it must fit
them better than the best single step does: two flat levels, one before and one
after a break between two neighbouring fixes.  One abrupt step, which is what
the tracker flags as an altitude jump or an instant direction change, is not a
rate to hold for minutes.

Uncertainty: an entry's own ``pos_sigma_m`` and ``pos_sigma_vel_ms`` when it has
them.  Without them, an ADS-B claim entry (the transponder's own fix) is left to
the prediction's transponder defaults, and every other position, a radar one,
gets the backend's own figures from services/solve_uncertainty.py:
RADAR_POS_SIGMA_M and RADAR_VEL_SIGMA_MS.
"""

from __future__ import annotations

import math
import numbers
import re
import statistics
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import accumulate, pairwise
from typing import Literal

import orjson

from config.constants import MN_DR_CAP_S
from core import state
from services import anomaly_alert_config as config
from services.anomaly_prediction import MotionState
from services.geo import valid_latlon
from services.id_utils import is_transponder_hex, multinode_hex_from_key, normalize_hex_key
from services.solve_uncertainty import _DARK_FLOOR_N2_M, _VEL_DEFAULT_MS

MAX_FIX_AGE_S = 60.0
HISTORY_WINDOW_S = 60.0
# Chosen value, not taken from a source: nearer fixes turn heading noise into a
# jump, and a republished measurement comes back hundredths of a second later.
MIN_FIX_SPACING_S = 1.0
# Chosen value, not taken from a source: a longer gap between two fixes is a
# dropout, and a rate is not fitted across one.
MAX_FIT_GAP_S = 10.0
MIN_FIT_FIXES = 3
MIN_FIT_SPAN_S = 20.0
# Chosen tolerances, not taken from a source: the RMS distance of the fixes
# from their fitted line below which a climb or turn counts as sustained.  Two
# large abrupt steps in a row, which the single-step comparison does not
# model, leave more than this.
CLIMB_FIT_RMS_MAX_M = 50.0
TURN_FIT_RMS_MAX_DEG = 5.0
# Chosen bounds, not taken from a source: whatever the fit says, a predicted
# path must not be thrown into space.  Two neighbouring fixes further apart
# than this rate are a jump, which ends the run a rate is fitted to.
MAX_CLIMB_MS = 100.0
MAX_TURN_RATE_DPS = 6.0
# A single-node solver position has no measured figure of its own, so it gets
# the backend's for its weakest measured solves: the 68% floor of a 2-node dark
# solve (SOLVE_SIGMA_DARK_FLOOR_N2_M) and the velocity sigma used when the
# tracker's filter has no state for a solve (SOLVE_SIGMA_VEL_DEFAULT_MS).
RADAR_POS_SIGMA_M = _DARK_FLOOR_N2_M
RADAR_VEL_SIGMA_MS = _VEL_DEFAULT_MS

_FT_TO_M = 0.3048
_UNSPECIFIED = "unspecified"
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_]*")
_ARC_SOURCE = "single_node_ellipse_arc"
# Claim entries in services/aircraft_feed.py: the position is the transponder's.
_TRANSPONDER_SOURCES = frozenset({"adsb_single_node", "adsb_multi_node"})

Fleet = Literal["real", "synthetic"]


@dataclass(frozen=True)
class AnomalousObject:
    """``predecessor_id`` is the id the same aircraft had before the solver re-keyed
    it (the entry's ``predecessor_hex``), or before another entry of the same
    object took over from it, else None; the watcher carries the episode and
    cooldown across it."""

    object_id: str
    anomaly_types: tuple[str, ...]
    fleet: Fleet
    state: MotionState
    predecessor_id: str | None = None


@dataclass(frozen=True, slots=True)
class _Fix:
    hex: str
    entry: dict
    lat: float
    lon: float
    alt_m: float
    t: float
    data_t: float
    speed_ms: float | None
    track_deg: float | None


def _number(value) -> float | None:
    """``value`` as a plain float when it is a finite number (numpy scalars too)."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _position(lat, lon) -> tuple[float, float] | None:
    lat, lon = _number(lat), _number(lon)
    if lat is None or lon is None or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return (lat, lon) if valid_latlon(lat, lon) else None


def _entries(frame: dict) -> Iterator[dict]:
    for entry in frame.get("aircraft") or ():
        if isinstance(entry, dict) and isinstance(entry.get("hex"), str) and entry["hex"]:
            yield entry


def _position_time(entry: dict, solved: bool, frame_now: float, seen: float) -> float:
    """When the placed position was true; the feed dead-reckons most of them to ``frame_now``."""
    if solved:
        return frame_now - seen
    if entry.get("multinode"):
        return frame_now - max(0.0, seen - MN_DR_CAP_S)
    return frame_now


def _fixes(frame: dict, now: float) -> Iterator[_Fix]:
    """Every entry of ``frame`` that can be placed in the sky with a fresh fix."""
    frame_now = _number(frame.get("now")) or 0.0
    for entry in _entries(frame):
        if entry.get("position_source") == _ARC_SOURCE:
            continue
        solved = _position(entry.get("solve_lat"), entry.get("solve_lon"))
        position = solved or _position(entry.get("lat"), entry.get("lon"))
        alt_ft = _number(entry.get("alt_geom"))
        if alt_ft is None:
            alt_ft = _number(entry.get("alt_baro"))
        if position is None or alt_ft is None:
            continue
        seen = _number(entry.get("seen")) or 0.0
        data_t = min(frame_now - seen, now)
        if now - data_t > MAX_FIX_AGE_S:
            continue
        gs, track = _number(entry.get("gs")), _number(entry.get("track"))
        moving = gs is not None and track is not None
        yield _Fix(
            hex=str(entry["hex"]),
            entry=entry,
            lat=position[0],
            lon=position[1],
            alt_m=alt_ft * _FT_TO_M,
            t=min(_position_time(entry, solved is not None, frame_now, seen), now),
            data_t=data_t,
            speed_ms=gs * 1852.0 / 3600.0 if moving else None,
            track_deg=track % 360.0 if moving else None,
        )


def _anomaly_types(raw) -> tuple[str, ...]:
    names = {str(name) for name in raw if isinstance(name, str) and name} if isinstance(raw, list | tuple) else ()
    return tuple(sorted(names)) or (_UNSPECIFIED,)


def _simulator_types(entry: dict, real_hexes: set[str]) -> tuple[tuple[str, ...], str] | None:
    """The types of the simulator's own flag on the object ``entry`` names, with
    that object's ground-truth key, else None.

    None too when the entry's hex or the ground-truth key is in ``real_hexes``,
    the real-only frame's.  ``ground_truth_meta`` is read by key only, never
    iterated: the simulator's pushes and the store GC keep changing it.
    """
    for link in (entry.get("ground_truth_hex"), entry.get("hex"), entry.get("adsb_hex")):
        key = normalize_hex_key(link) if isinstance(link, str) else ""
        meta = state.ground_truth_meta.get(key) if key else None
        if meta is not None:
            break
    else:
        return None
    if not (isinstance(meta, dict) and meta.get("is_anomalous")) or {key, normalize_hex_key(entry["hex"])} & real_hexes:
        return None
    event = meta.get("anomaly_event")
    return ((event,) if isinstance(event, str) and _EVENT_NAME.fullmatch(event) else (_UNSPECIFIED,)), key


def _identity(entry: dict, ground_truth_key: str | None) -> str:
    """The physical object a flagged ``entry`` is a copy of, as a key."""
    if ground_truth_key:
        return ground_truth_key
    adsb = normalize_hex_key(entry.get("adsb_hex"))
    return adsb if is_transponder_hex(adsb) else normalize_hex_key(entry["hex"])


def _clamp(value: float, bound: float) -> float:
    return max(-bound, min(bound, value))


def _level_squares(values: list[float]) -> float:
    """What one flat level leaves: the sum of squared distances of ``values`` from their mean."""
    mean = statistics.fmean(values)
    return math.fsum((value - mean) ** 2 for value in values)


def _sustained_rate(samples: list[tuple[float, float]], max_rate: float, rms_max: float) -> float:
    """The least-squares slope of value against time over the newest clean run, when it holds, else 0.0.

    ``samples`` are (time, value) in time order.  The run ends at any pair of
    neighbours more than MAX_FIT_GAP_S apart or changing faster than ``max_rate``.
    """
    start = 0
    for i, ((t0, v0), (t1, v1)) in enumerate(pairwise(samples), start=1):
        if t1 - t0 > MAX_FIT_GAP_S or abs(v1 - v0) > max_rate * (t1 - t0):
            start = i
    run = samples[start:]
    if len(run) < MIN_FIT_FIXES or run[-1][0] - run[0][0] < MIN_FIT_SPAN_S:
        return 0.0
    # Times from the run's first fix: epoch seconds squared would swamp the sums.
    times = [t - run[0][0] for t, _ in run]
    values = [value for _, value in run]
    slope, intercept = statistics.linear_regression(times, values)
    squares = math.fsum((value - (intercept + slope * t)) ** 2 for t, value in zip(times, values))
    # One abrupt step is exactly what the tracker flags, so the line has to fit
    # the run better than the best single step (two flat levels) does.
    step = min(_level_squares(values[:k]) + _level_squares(values[k:]) for k in range(1, len(values)))
    return slope if math.sqrt(squares / len(run)) <= rms_max and squares < step else 0.0


def _history_climb(history) -> float:
    return _sustained_rate([(t, alt) for t, alt, _ in history], MAX_CLIMB_MS, CLIMB_FIT_RMS_MAX_M)


def _track_step(before: float, after: float) -> float:
    """The turn from one track to the next, in (-180, 180]; positive is clockwise."""
    return 180.0 - (180.0 - (after - before)) % 360.0


def _history_turn_rate(history) -> float:
    tracked = [(t, track) for t, _, track in history if track is not None]
    # Unwrapped: each fix's track is the previous one plus the turn between them,
    # so neighbours differ by exactly that turn.
    unwrapped = accumulate((_track_step(a, b) for (_, a), (_, b) in pairwise(tracked)), initial=0.0)
    samples = [(t, heading) for (t, _), heading in zip(tracked, unwrapped)]
    return _sustained_rate(samples, MAX_TURN_RATE_DPS, TURN_FIT_RMS_MAX_DEG)


class AnomalySource:
    """Reads the published frames; keeps each object's fixes of the last minute."""

    def __init__(self) -> None:
        self._history: dict[str, deque[tuple[float, float, float | None]]] = {}
        self._multinode_hexes: dict[str, str] = {}
        # Identity -> (the id its object was last returned under, when).
        self._returned: dict[str, tuple[str, float]] = {}
        self._real_source: bytes | None = None
        self._real_frame: dict = {}

    def scan(self, *, now: float, include_synthetic: bool, types: frozenset[str] | None) -> list[AnomalousObject]:
        """The flagged objects with a fresh fix whose types meet ``types`` (None: all), by object id."""
        real = self._real()
        frames: list[tuple[Fleet, dict]] = [("real", real)]
        if include_synthetic:
            public = state.latest_aircraft_json_public
            frames.append(("synthetic", public if isinstance(public, dict) else {}))
        real_flagged = {entry["hex"] for entry in _entries(real) if entry.get("is_anomalous")}
        real_hexes = {normalize_hex_key(entry["hex"]) for entry in _entries(real)}
        flagged: dict[str, tuple[Fleet, _Fix, tuple[str, ...], str]] = {}
        for fleet, frame in frames:
            for fix in _fixes(frame, now):
                self._record(fix)
                key = None
                if fix.entry.get("is_anomalous"):
                    skip = fleet == "synthetic" and fix.hex in real_flagged
                    found = None if skip else _anomaly_types(fix.entry.get("anomaly_types"))
                else:
                    simulated = _simulator_types(fix.entry, real_hexes) if fleet == "synthetic" else None
                    found, key = simulated or (None, None)
                if found is None:
                    continue
                held = flagged.get(fix.hex)
                if held is None or fix.data_t > held[1].data_t:
                    flagged[fix.hex] = (fleet, fix, found, _identity(fix.entry, key))
        for stale in [h for h, fixes in self._history.items() if fixes[-1][0] < now - HISTORY_WINDOW_S]:
            del self._history[stale]
        gap = config.episode_gap_s()
        self._returned = {i: last for i, last in self._returned.items() if now - last[1] <= gap}

        copies: dict[str, list[tuple[Fleet, _Fix, tuple[str, ...]]]] = {}
        for fleet, fix, found, identity in flagged.values():
            copies.setdefault(identity, []).append((fleet, fix, found))
        solver_climbs: dict[str, float] | None = None
        out = []
        for identity, group in copies.items():
            anomaly_types = tuple(sorted({name for _, _, found in group for name in found}))
            if types is not None and types.isdisjoint(anomaly_types):
                continue
            own = [copy for copy in group if normalize_hex_key(copy[1].hex) == identity]
            _, fix, _ = max(own or group, key=lambda copy: (copy[1].data_t, copy[1].hex))
            fleet = "real" if any(copy[0] == "real" for copy in group) else "synthetic"
            object_id = fix.hex
            climb = None
            if fix.entry.get("multinode"):
                if solver_climbs is None:
                    solver_climbs = self._solver_climbs()
                climb = solver_climbs.get(object_id)
            last = self._returned.get(identity)
            predecessor = last[0] if last and last[0] != object_id else fix.entry.get("predecessor_hex")
            if not isinstance(predecessor, str) or predecessor in ("", object_id):
                predecessor = None
            self._returned[identity] = (object_id, now)
            out.append(AnomalousObject(object_id, anomaly_types, fleet, self._motion(fix, climb), predecessor))
        return sorted(out, key=lambda obj: obj.object_id)

    def _real(self) -> dict:
        """The real-only frame, parsed once per published payload.

        No parsed copy exists to reuse: the flush keeps only the frame's bytes
        on state (services/tasks/aircraft_flush.py) and the viewport index only
        each entry's (services/viewport.py).  The flush publishes more often than
        the watcher scans, so this is about one parse per scan: some 28 ms on a
        laptop for 3000 entries with full trails (10 MB), about 0.6% of a 5 s
        scan interval.
        """
        source = state.latest_real_aircraft_json_bytes
        if source is not self._real_source:
            frame = orjson.loads(source)
            self._real_frame = frame if isinstance(frame, dict) else {}
            self._real_source = source
        return self._real_frame

    def _record(self, fix: _Fix) -> None:
        fixes = self._history.setdefault(fix.hex, deque())
        if fixes and fix.data_t - fixes[-1][0] < MIN_FIX_SPACING_S:
            return
        fixes.append((fix.data_t, fix.alt_m, fix.track_deg))
        while fix.data_t - fixes[0][0] > HISTORY_WINDOW_S:
            fixes.popleft()

    def _solver_climbs(self) -> dict[str, float]:
        """Published multinode hex -> the solver's vertical speed, where it is trusted."""
        with state.multinode_tracks_lock:
            rows = [(key, r.get("vel_up"), r.get("vel_untrusted")) for key, r in state.multinode_tracks.items()]
        hexes = self._multinode_hexes
        for gone in hexes.keys() - {key for key, _, _ in rows}:
            del hexes[gone]
        climbs = {}
        for key, vel_up, untrusted in rows:
            if key not in hexes:
                hexes[key] = multinode_hex_from_key(key)
            climb = _number(vel_up)
            if climb is not None and not untrusted:
                climbs[hexes[key]] = climb
        return climbs

    def _motion(self, fix: _Fix, solver_climb: float | None) -> MotionState:
        history = self._history.get(fix.hex, ())
        climb = solver_climb if solver_climb is not None else _history_climb(history)
        transponder = fix.entry.get("position_source") in _TRANSPONDER_SOURCES
        pos_sigma = _number(fix.entry.get("pos_sigma_m"))
        if pos_sigma is None or pos_sigma <= 0:
            pos_sigma = None if transponder else RADAR_POS_SIGMA_M
        vel_sigma = _number(fix.entry.get("pos_sigma_vel_ms"))
        if vel_sigma is None or vel_sigma < 0:
            vel_sigma = None if transponder else RADAR_VEL_SIGMA_MS
        return MotionState(
            lat=fix.lat,
            lon=fix.lon,
            alt_m=fix.alt_m,
            t=fix.t,
            speed_ms=fix.speed_ms,
            track_deg=fix.track_deg,
            climb_ms=_clamp(climb, MAX_CLIMB_MS),
            turn_rate_dps=_clamp(_history_turn_rate(history), MAX_TURN_RATE_DPS),
            pos_sigma_m=pos_sigma,
            vel_sigma_ms=vel_sigma,
        )
