"""Centralised mutable state shared across modules.

Every global dict / set / queue that multiple parts of the server touch
lives here so imports are unambiguous and circular-dependency-free.
"""

import logging
import math
import os
import threading
import time
from collections import defaultdict, deque

from retina_analytics.association import InterNodeAssociator
from retina_analytics.manager import NodeAnalyticsManager
from retina_analytics.reputation import set_penalty_scale
from retina_custody.models import NodeIdentity

from config.constants import (
    ADSB_NODE_FIX_PRECEDENCE_S,
    ANOMALY_LOG_MAX,  # noqa: F401 — re-exported, used via state.ANOMALY_LOG_MAX
    ASSOC_ALT_LAYERS_KM,
    ASSOC_GRID_STEP_KM,
    ASSOC_MAX_NEIGHBORS,
    ASSOC_MAX_PAIRS_PER_ROUND,
    ASSOC_MIN_INTERVAL_S,
    FRAME_STARVATION_MIN_FRAMES,
    FT_TO_M,
    GROUND_TRUTH_MAX,  # noqa: F401 — re-exported, used via state.GROUND_TRUTH_MAX
    N2_CONFIRM_MIN_EPOCHS,
    N2_CONFIRM_MIN_SPAN_S,
    REPUTATION_PENALTY_SCALE,
    TRACK_HISTORY_MAX,  # noqa: F401 — re-exported, used via state.TRACK_HISTORY_MAX
    as_num,
)
from core.frame_queue import ShardedFrameQueue

# ── Coverage / analytics persistence ──────────────────────────────────────────
COVERAGE_STORAGE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "coverage_data")

# ── Connected node state tracking ─────────────────────────────────────────────
connected_nodes: dict[str, dict] = {}
# node_id → {config_hash: str, config: dict, status: str,
#            last_heartbeat: ISO-8601 str, peer: str, is_synthetic: bool,
#            capabilities: dict, node_ref: str}
# node_ref is present on mirrored nodes only; see services/node_refs._mirrored_ref.
# status is set locally to "active" on ingest and "disconnected" when the TCP
# peer drops, but a heartbeat overwrites it with whatever the node reported, so
# it is not a closed set — do not branch on it as if it were.

# The times (time.time()) of each node's latest FRAME_STARVATION_MIN_FRAMES
# frames at the frame workers. Written from worker threads, so only through
# record_node_frame and read through recent_node_frames.
node_recent_frames: dict[str, deque] = {}
node_recent_frames_lock = threading.Lock()
# When the frame-starvation check first saw each node online, dropped when it
# goes offline. Touched only on the event loop. Neither this nor the frame
# record survives a restart, so a node is judged a full window after the check
# first sees it: after a deploy, a registration or a return from offline alike.
node_heard_since: dict[str, float] = {}
# The state each node last reported on its heartbeat, and since when (epoch
# seconds): a copy of node_reports for the health check, which cannot await the
# database. Diagnostic only; see services/node_report_store.
node_reported_state: dict[str, tuple[str, float]] = {}

# Empirical FOV (see retina_analytics.empirical_coverage / manager /
# association).  off/shadow/active, ASSOC_CLAIM_MODE precedent — an
# unrecognised value falls back to "off" rather than raising.  Read here
# rather than in config/constants.py for the same reason _ASSOC_CLAIM_MODE
# is: this module's construction of node_analytics/node_associator below is
# the use site, and constants.py's header rule is that env vars are read
# there.  Default "off" is byte-identical to every behaviour that predates
# this flag.
FOV_MODE = os.getenv("FOV_MODE", "off").lower()
if FOV_MODE not in ("off", "shadow", "active"):
    FOV_MODE = "off"

# ADS-B-seeded detection assignment (see retina_analytics.association.
# _adsb_seed_round).  off/shadow/active, same ASSOC_CLAIM_MODE precedent as
# FOV_MODE above — an unrecognised value falls back to "off" rather than
# raising.
ADSB_SEED_MODE = os.getenv("ADSB_SEED_MODE", "off").lower()
if ADSB_SEED_MODE not in ("off", "shadow", "active"):
    ADSB_SEED_MODE = "off"

# Known-target claiming lane (see services/known_claiming.py).  The acting
# value is "binding" rather than the "active" every other mode flag uses:
# a claim *binds* a detection to a transponder identity and removes it from
# the dark pool — naming the mode after the mechanism keeps "is this claim
# binding?" answerable by reading the flag.  Default "binding", unlike every
# sibling's "off": the lane cleared its shadow soak, and the claims registry
# it fills is now load-bearing for three consumers — the known-lane solver,
# the per-node trust residuals, and the single-node ADS-B display section of
# the feed (services/aircraft_feed.py), whose entries only make sense once a
# claimed detection has actually left the dark pool.  An unrecognised value
# still falls back to "shadow" rather than to this default: the degradation
# target for a typo is the inert mode, not the acting one.
KNOWN_LANE_MODE = os.getenv("KNOWN_LANE_MODE", "binding").lower()
if KNOWN_LANE_MODE not in ("off", "shadow", "binding"):
    KNOWN_LANE_MODE = "shadow"

# How the n>=3 solve gets its altitude (see services/tasks/solver.py's
# _solve_best_altitude).  sweep/free, read here rather than in that module so
# it sits with its sibling mode flags and a test can monkeypatch it without
# reimporting the solver.
#   sweep (default) — solve once per fixed altitude layer, keep the lowest
#           rms_delay.  Six pool round trips per candidate, and an altitude
#           quantised to the ladder: layers are 2 km apart, so the pin is
#           systematically up to 1 km wrong and that error lands in the
#           residual the reject gate reads.
#   free  — one pool call to retina_geolocator's multi-start helper, which
#           solves altitude as a sixth unknown, started from
#           SOLVER_FREE_ALT_STARTS of those layers.
# Not off/shadow/active: there is no shadow here, because the two modes
# produce the same shape of result and the history record carries
# altitude_mode either way — running both would double the solver's cost to
# learn what one deploy of each already says.  An unrecognised value falls
# back to "sweep", the same degrade-to-inert rule the sibling flags use.
SOLVER_ALT_MODE = os.getenv("SOLVER_ALT_MODE", "sweep").lower()
if SOLVER_ALT_MODE not in ("sweep", "free"):
    SOLVER_ALT_MODE = "sweep"

# How many start altitudes the free mode hands that helper.  Read here beside
# the mode it qualifies; _free_alt_starts in services/tasks/solver.py clamps it
# into [1, len(layers)] against the ladder that module owns.  1 starts at the
# layer nearest the association guess — where the sweep would have pinned;
# more is a window around it.
#
# The default is 1 because three starts did not pay for themselves: over 1019
# free-mode solves on test, the three starts' rms_delay differed by more than
# 0.1 us in 13 of them, and the nearest-layer start was more than 0.5 us worse
# than the best start in 2.  That is ~0.2% of solves helped for 3x the solver
# CPU, and the pool — not the altitude ladder — is what this deployment is
# short of (~1.7 attempts/s against a 2.0 s average latency on two workers).
# The knob stays because the reason for several starts is the LM's locality,
# which is a property of the geometry rather than of this fleet: nodes lying
# nearer a bistatic ellipse than these can send a single start to the wrong
# side of it, and finding that out should not need a code change.
SOLVER_FREE_ALT_STARTS = max(1, int(os.getenv("SOLVER_FREE_ALT_STARTS", "1")))

# Measurement epoch alignment (see services/tasks/solver.align_measurement_epochs).
# on/off rather than the off/shadow/active triple its neighbours use: there is
# nothing to shadow — the correction is a closed-form dead-reckoning of each
# delay along its own measured Doppler, so a dry run would produce the same
# number the acting run applies and observe nothing extra.  Default "on",
# because leaving it off is the bug: nodes sample at independent phases and the
# solver treats their measurements as simultaneous, so a 250 m/s target charges
# up to ~1 us of delay error per second of skew (measured ~0.3 us rms at 2 s
# skew on the fleet) straight to the 3 us rms gate.  The flag exists so the
# alignment can be turned off live without a rollback if it ever misbehaves.
SOLVER_EPOCH_ALIGN = os.getenv("SOLVER_EPOCH_ALIGN", "on").strip().lower() != "off"

# Dark track following (see services/dark_follow.py) — the same top-down claim
# as the known lane, against established mn-dark-* tracks instead of ADS-B
# identities.  Same three-way vocabulary, and the same fallback discipline: an
# unrecognised value degrades to the inert-for-the-feed mode.  Default
# "shadow", unlike KNOWN_LANE_MODE's "binding", because this lane decides which
# aircraft the map believes in without a transponder to check itself against —
# it earns its soak before it binds.  Claiming rides the known lane's per-frame
# stage, so this is inert whenever KNOWN_LANE_MODE is off (an ADS-B aircraft
# must never lose a detection to a dark pseudo-state, and that precedence needs
# the ADS-B claims to have been made first).
DARK_FOLLOW_MODE = os.getenv("DARK_FOLLOW_MODE", "shadow").lower()
if DARK_FOLLOW_MODE not in ("off", "shadow", "binding"):
    DARK_FOLLOW_MODE = "shadow"

# Node-side tracking (services/node_tracks.py).  "off": a node's tracks are
# filed and its pipeline keeps the in-process tracker.  "live": the first frame
# a node sends with tracks replaces its pipeline's tracker with the node's own.
# Off by default so that an environment opts in, which is what lets one run
# node tracks while another, fed the same frames through the mirror, keeps the
# in-process tracker to compare against.  An unrecognised value is "off".
NODE_TRACKS_MODE = os.getenv("NODE_TRACKS_MODE", "off").lower()
if NODE_TRACKS_MODE not in ("off", "live"):
    NODE_TRACKS_MODE = "off"

node_analytics = NodeAnalyticsManager(storage_dir=COVERAGE_STORAGE_DIR, fov_mode=FOV_MODE)

# Every reputation penalty in retina-analytics is multiplied by this, and the
# default is 0 — no node can be blocked by a penalty (see
# config/constants.REPUTATION_PENALTY_SCALE for why, and
# backend/scripts/unblock_nodes.py for clearing blocks a snapshot already
# carries).  It is a process-wide ClassVar, so it has to be set before
# anything reads it: at import here it lands before restore_snapshot()
# rebuilds the NodeReputation objects and before the reputation evaluator's
# first pass, which are the only two things that could act on it.  Logged
# from main.py's startup, not here: this runs before logging.basicConfig,
# where an INFO line is dropped.
set_penalty_scale(REPUTATION_PENALTY_SCALE)


def _coverage_limit_for(node_id: str):
    """Shrink-only empirical prior for one node, from accumulated ADS-B fixes.

    Injected rather than imported so retina-analytics keeps knowing nothing
    about NodeAnalyticsManager, the same shape cv_fit used.
    """
    return node_analytics.coverage_limit_for(node_id)


def _learned_fov_for(node_id: str):
    """The learned-FOV state for one node, or None — see
    NodeAnalyticsManager.learned_fov_for.

    Passed to InterNodeAssociator as fov_provider ONLY when FOV_MODE is
    active (below): off/shadow construct the associator with fov_provider
    unset, so every geo.fov stays None and the overlap grids this module
    builds are byte-identical to before FOV_MODE existed.  The solver's beam
    gate (services/tasks/solver.py) reads node_analytics.learned_fov_for
    directly instead of through this — it runs per-solve, not at
    registration, and shadow mode needs the state even though the associator
    must not.
    """
    return node_analytics.learned_fov_for(node_id)


# Top-down tracklet claiming (see retina_analytics.association._claim_round).
# off/shadow/active, following the SOLVER_CONSENSUS_MODE precedent.  Read
# here rather than in config/constants.py: constants.py's header rule is
# that env vars are read at their use site, and this module's construction
# of node_associator below is that site.
_ASSOC_CLAIM_MODE = os.getenv("ASSOC_CLAIM_MODE", "off").lower()


def _global_tracks_for_claiming():
    """Unlocked snapshot of currently-published dark tracks, in the
    claiming provider contract InterNodeAssociator documents on
    global_track_provider.

    list(dict.items()) — the same unlocked read pattern _coverage_limit_for
    and every other snapshot provider in this file uses; a concurrent
    solver-thread write racing this read loses at worst one entry to a
    stale round, not a corrupted one.

    Only mn-dark-* keys are claimable: an ADS-B-tagged track already has an
    external identity (a transponder hex) and must never be re-derived by
    top-down projection — mirrors "only dark tracks are claimable" at
    multinode_identity.py's multinode_key_decision.  Eligibility filtering, the
    DR-age cap and the CLAIM_MAX_GLOBAL_TRACKS truncation are applied by the
    CONSUMER, not here — this stays a dumb snapshot so the offline bench
    measures the shipped filtering.  For the associator's own claiming round
    that consumer is the lib (association._claim_round); the known lane calls
    this provider directly and so applies the same three itself (see
    known_claiming._dark_global_projections).
    """
    out = []
    for key, rec in list(multinode_tracks.items()):
        if not key.startswith("mn-dark-"):
            continue
        out.append(
            {
                "key": key,
                "lat": rec.get("lat"),
                "lon": rec.get("lon"),
                "alt_m": rec.get("alt_m", 0.0),
                "vel_east": rec.get("vel_east", 0.0),
                "vel_north": rec.get("vel_north", 0.0),
                "vel_up": rec.get("vel_up", 0.0),
                "timestamp_ms": rec.get("timestamp_ms", 0),
                "n_nodes": rec.get("n_nodes", 0),
                "solve_count": rec.get("solve_count", 0),
            }
        )
    return out


def adsb_derived_fields(rec: dict) -> dict:
    """The SI-unit fields the seeding provider contract adds to a raw feed
    record: metres of altitude and the ground-speed/track vector in m/s.

    Called at WRITE time by every path that populates adsb_aircraft (the TCP
    handler, the frame processor's non-TCP extraction, and the sim ingest
    route) so _adsb_for_seeding does not re-derive them for the whole cache
    on every read — the provider is called once per frame per node, the cache
    holds the whole live fleet, and this is three trig calls and three
    coercions per aircraft per call.

    ADS-B ships non-numeric sentinels in numeric fields — alt_baro is the
    literal string "ground" for on-ground aircraft — so coerce before
    arithmetic; one such record would otherwise throw on every frame for as
    long as it stayed live.
    """
    gs_ms = as_num(rec.get("gs")) * 0.514444
    trk = math.radians(as_num(rec.get("track")))
    return {
        "alt_m": as_num(rec.get("alt_baro")) * FT_TO_M,
        "vel_east": gs_ms * math.sin(trk),
        "vel_north": gs_ms * math.cos(trk),
        # Alias of last_seen_ms under the name the seeding provider contract
        # uses.  Carried on the stored record rather than mapped on read so
        # the snapshot below can hand out the record itself; last_seen_ms
        # stays the field every other reader of adsb_aircraft looks at, and
        # is still stamped where it always was.
        "timestamp_ms": rec.get("last_seen_ms", 0),
    }


def node_world(node_id: str) -> str:
    """Which world this node's echoes come from: "sim" for synthetic/test
    nodes, "real" for hardware.

    The single authority for the question — known_claiming's world gate, the
    associator's seed-verification gate (node_world_provider below) and the
    frame processor's auto-tag filter all key on it, and two resolvers that
    could disagree would let one consumer accept what another rejects.  The
    CONFIG handshake's verdict (which honours the node's own is_synthetic
    claim) wins when the node is registered; a node that never completed the
    TCP handshake — HTTP ingest, tests — falls back to the same prefix rule
    the handshake defaults to."""
    info = connected_nodes.get(node_id)
    if info is not None and "is_synthetic" in info:
        return "sim" if info["is_synthetic"] else "real"
    # Function-local: tcp_handler imports this module at import time.
    from services.tcp_handler import is_synthetic_node

    return "sim" if is_synthetic_node(node_id) else "real"


def _polled_candidates(rx: tuple[float, float] | None) -> dict[str, dict]:
    """adsb_fallback's records as one hex-keyed dict, a new one per call.

    With a node's rx, its own cell's answer alone: that region covers the node
    and its detection range, so no other cell holds an aircraft it can see.
    Without, every cell's, the newest where two regions answered one hex.
    """
    # Function-local, as in node_world: core.state is imported before services.
    from services.adsb_regions import cell_of, is_position_absent, is_usable

    cells = adsb_fallback
    if rx is not None:
        # The same order regions_for_nodes applies: (0, 0) passes is_usable.
        if is_position_absent(*rx) or not is_usable(*rx):
            return {}
        return dict(cells.get(cell_of(*rx), {}))
    out: dict[str, dict] = {}
    for cell in list(cells.values()):
        for hexn, rec in cell.items():
            held = out.get(hexn)
            if held is None or rec["last_seen_ms"] > held["last_seen_ms"]:
                out[hexn] = rec
    return out


def _adsb_for_seeding(rx: tuple[float, float] | None = None) -> dict[str, dict]:
    """Unlocked snapshot of currently-live ADS-B fixes, in the seeding
    provider contract InterNodeAssociator documents on adsb_provider.

    list(dict.items()) — the same unlocked read pattern
    _global_tracks_for_claiming uses; a concurrent frame-worker write racing
    this read loses at worst one entry to a stale round, not a corrupted
    one.  Dumb snapshot, no age filtering here — the LIB applies freshness
    and gating, so the offline bench measures the shipped filtering.

    Shallow: the values are the stored records themselves, which every
    consumer of this provider treats as read-only.  The derived fields are
    already on them (see adsb_derived_fields), so the only per-call work is
    dropping records with an unusable position.

    adsb_fallback's candidates lie beneath, scoped to the node at ``rx`` when
    one is given (see _polled_candidates).  A node's own fix for a hex stands
    unless the polled one is more than ADSB_NODE_FIX_PRECEDENCE_S newer, so
    each hex is offered once.  That comparison is made on our clock, the node
    record's recv_ms where it has one: its last_seen_ms is the node's clock,
    and a node running slow would otherwise lose every tag it sends.  The poller validates and derives its records
    before publishing them.
    """
    out = _polled_candidates(rx)
    for hexn, rec in list(adsb_aircraft.items()):
        lat, lon = rec.get("lat"), rec.get("lon")
        if lat is None or lon is None or not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        polled = out.get(hexn)
        if polled is not None:
            node_ms = rec.get("recv_ms", rec.get("last_seen_ms", 0))
            if polled["last_seen_ms"] - node_ms > ADSB_NODE_FIX_PRECEDENCE_S * 1000:
                continue
        if "alt_m" in rec:
            out[hexn] = rec
            continue
        # Fallback for a record no writer derived — a write path that has not
        # been updated, or state carried across a restart.  Degrades to the
        # old per-read cost, never to a zero-velocity fix, which would dead-
        # reckon a moving aircraft to a standstill and quietly lose its claims.
        out[hexn] = {
            "hex": hexn,
            "lat": lat,
            "lon": lon,
            "alt_baro": rec.get("alt_baro", 0),
            "gs": rec.get("gs", 0),
            "track": rec.get("track", 0),
            "flight": rec.get("flight", ""),
            # Carried so the degraded copy keeps claiming's world gate honest;
            # absent on the source record stays absent (= ungated) here too.
            **({"world": rec["world"]} if "world" in rec else {}),
            **adsb_derived_fields(rec),
        }
    return out


node_associator = InterNodeAssociator(
    grid_step_km=ASSOC_GRID_STEP_KM,
    # 1 km layers from 1 to 12 km instead of the library's six-layer default.
    # The association altitude is what an n=2 solve's position error is made
    # of (see constants._assoc_alt_layers_km for the measurement), and the
    # library keeps the old ladder so its own tests and bench are unchanged.
    altitudes_km=ASSOC_ALT_LAYERS_KM,
    coverage_provider=_coverage_limit_for,
    # Active only (see _learned_fov_for) — shadow still computes/counts the
    # FOV verdict at the solver gate, but must not touch the overlap grid,
    # so off/shadow's association geometry is unchanged by this flag.
    fov_provider=(_learned_fov_for if FOV_MODE == "active" else None),
    claim_mode=_ASSOC_CLAIM_MODE,
    global_track_provider=_global_tracks_for_claiming,
    # Passed explicitly because ASSOC_MIN_INTERVAL_S was dead config: defined
    # here but never reaching the associator, which used its own hardcoded
    # copy, so tuning it did nothing.
    assoc_interval_s=ASSOC_MIN_INTERVAL_S,
    # No inline fit: the epochs travel with the candidate and the solver
    # worker runs the fit on its own threads.  An 86 ms LM solve on the
    # frame path is frame latency.
    # cv_chi2_max is deliberately NOT passed: with cv_fit=None the associator
    # never scores anything, so the parameter is inert here — passing
    # N2_CONFIRM_CHI2_MAX made it a live-looking dead wire.  The threshold
    # that actually gates n=2 publication is the solver worker's
    # _N2_CONFIRM_CHI2_MAX, bound from the same constant.
    cv_fit=None,
    cv_min_epochs=N2_CONFIRM_MIN_EPOCHS,
    cv_min_span_s=N2_CONFIRM_MIN_SPAN_S,
    # Both were dead config in the same way assoc_interval_s had been: defined
    # here, never passed, with the library falling back to its own value.  The
    # neighbour cap in particular only ever applied on the detection path, so
    # the live one was uncapped.
    max_neighbors=ASSOC_MAX_NEIGHBORS,
    max_pairs_per_round=ASSOC_MAX_PAIRS_PER_ROUND,
    adsb_seed_mode=ADSB_SEED_MODE,
    adsb_provider=_adsb_for_seeding,
    # The provider's snapshot mixes worlds (see node_world above); the
    # associator's seed round refuses to verify a node's tag against a state
    # from the other world.  Counted lib-side as adsb_seed_world_rejects.
    node_world_provider=node_world,
)

# ── Per-node tracker pipelines (lazy-created per connecting node) ─────────────
node_pipelines: dict = {}  # node_id → PassiveRadarPipeline

# ── Pre-aggregated geolocated aircraft (hex → (GeolocatedTrack, config dict))
# Updated incrementally by _run_geolocation() during frame processing so the
# flush task doesn't need to iterate all 915 pipelines × their tracks.
active_geo_aircraft: dict = {}

# ── Multi-node solver results ─────────────────────────────────────────────────
multinode_tracks: dict[str, dict] = {}

# Append-only buffer of solve results for the track Parquet stream.
# Drained periodically by services.tasks.track_archive.track_flush_task.
# maxlen guards against runaway growth if the flush task ever stalls.
track_archive_buffer: deque[dict] = deque(maxlen=10000)

# Per-solve MLAT history for the debug panel: every solver outcome (published
# or gate-rejected), ~30 min retention.  Queried by /api/test/mlat-history so
# an individual map marker's solves can be looked up and checked by its
# mn<sha256[:10]> hex.  maxlen is a hard memory cap (~300 B/record);
# age-pruning happens on write in the solver's recording helper.
MLAT_HISTORY_MAX = 8000
mlat_solve_history: deque = deque(maxlen=MLAT_HISTORY_MAX)

# The known lane's own records, same shape and same cap, in a SEPARATE deque.
# One shared deque made the cap a race between the lanes rather than a
# retention rule: the known lane attempts a solve per claimed hex per pass and
# on the test fleet wrote ~4 200 records per 10 min against the dark lane's
# ~265, so the 8 000-record cap held barely ~18 min of history even though
# /api/test/mlat-history and /api/test/solver-stats both accept a 35 min
# window and the solver age-prunes at 35 min.  A dark record was therefore
# evicted by known-lane volume long before it aged out, and a caller asking
# for 35 min got a silently truncated answer.  Split, each lane gets the full
# age window at its own rate; readers merge the two (solver_report.py's
# _merged_solve_history) so nothing that used to be visible disappeared, and
# report window_effective_minutes so any remaining truncation is legible.
mlat_solve_history_known: deque = deque(maxlen=MLAT_HISTORY_MAX)

# ── ADS-B positions reported inside detection frames ──────────────────────────
adsb_aircraft: dict[str, dict] = {}
# normalize_hex_key'd hex → one record, built in services/tcp_handler and
# extended by adsb_derived_fields; see services/feed_helpers.adsb_store for the
# staleness rule that orders writes. last_seen_ms is the node's clock and
# recv_ms is ours, so the two are not interchangeable.
adsb_fixes_by_reporter: dict[str, dict[str | None, dict]] = {}
# hex → {reporter: record}: each reporter's latest fix of that hex, the same
# record objects adsb_store publishes to adsb_aircraft, kept even when another
# reporter's newer fix took the shared record.  reporter is the reporting
# node's id, or None for the simulator's own fleet (sim ingest, world "sim"
# only; its relay of real traffic never lands here).  Written only while
# ADSB_SNAPSHOT_ENABLED, by services/feed_helpers.note_adsb_reporter; read and
# pruned only by services/tasks/adsb_snapshot.py; never published, because a
# reporter's fixes trace that node's coverage.  Unlocked like adsb_aircraft:
# the event loop and the frame workers write it, so a reader copies a dict
# (list(d.items())) before iterating it.

# ── ADS-B claim candidates polled from adsb-service (ADSB_FALLBACK_ENABLED) ───
# Lattice cell -> hex -> record, one entry per query region (see
# services/adsb_regions.py), keyed by the cell its nodes share.  A region covers
# each member plus its detection range, so a node's own cell holds every
# aircraft it can see and no other needs asking.  Records have adsb_aircraft's
# shape, world "real", and are written only by services/tasks/adsb_fallback.py.
# Kept apart from adsb_aircraft so the feed and every reader of a node's own
# ADS-B never see them.  Replaced whole each cycle, never edited, so an unlocked
# reader holds one cycle's view: read it as state.adsb_fallback at the point of
# use, not through an imported name.
adsb_fallback: dict[tuple[int, int], dict[str, dict]] = {}
# Cycles that left regions unasked (a 429, or the interval ran out), and single
# region fetches that failed.
adsb_fallback_truncated_cycles: int = 0
adsb_fallback_region_errors: int = 0
# ADS-B snapshots discarded because the write buffer was full, and snapshot
# cycles that found the privacy policy unreadable.
adsb_snapshot_dropped: int = 0
adsb_snapshot_publication_unavailable: int = 0

# ── Known-target claims registry (KNOWN_LANE_MODE) ────────────────────────────
# Written by services/known_claiming.py once per frame; the interface between
# the claiming stage, the known-lane solver, and the per-node trust residuals.
# Keyed by normalize_hex_key'd ICAO hex; each deque holds per-detection claim
# records, newest last:
#   {"node_id": str, "delay_us": float, "doppler_hz": float,
#    "pred_delay_us": float, "pred_doppler_hz": float, "ts_ms": int,
#    "adsb_fix": {lat, lon, alt_baro, gs, track, fix_ts_ms},
#    "contested": bool}
# Both the measured and the predicted observation are carried: the known-lane
# solver consumes the measured values, the trust path consumes
# measured-minus-predicted, and neither can recompute the prediction later —
# it was made against a dead-reckoned fix that is gone by then.
# Unlocked, same discipline as adsb_aircraft above: frame workers append via
# setdefault (atomic under the GIL, and deque.append is too), readers snapshot
# with list(...); a racing reader loses at worst the newest claim to its next
# poll, never a corrupted record.  Stale hexes are pruned by
# feed_gc.prune_stale_stores alongside the other per-hex stores.
# maxlen 64 ≈ one minute of claims from a couple of nodes at observed frame
# cadence — enough history for a residual trend, bounded per hex.
KNOWN_CLAIMS_PER_HEX_MAX = 64
known_claims: dict[str, deque] = {}

# ── Known-track holds: the link a claim leaves behind ─────────────────────────
# Written by services/known_claiming.py on every claim for (node, hex); read
# by the same module's hold path on the next frame from that node.
#   node_id -> hex -> {"delay_us", "doppler_hz", "ts_ms",
#                      "prev_delay_us", "prev_doppler_hz", "prev_ts_ms",
#                      "fix": the claim's adsb_fix (original fix_ts_ms),
#                      "world", "n_claims", "n_hold"}
# A claim is evidence that THIS node's echo of THIS hex sits at that
# (delay, Doppler); the transponder fix that first supplied the identity is
# not needed to keep believing it one frame later.  So the entry is the node's
# own measured track of the aircraft, and the hold path predicts the next
# frame's observation from it — which is what keeps a linked track linked
# after the tags stop and the cached fix ages out, instead of falling into the
# dark pool as a fresh ghost beside the aircraft it belongs to.
# Two samples, not one: the Doppler rate needs a difference, and a rate from
# ADS-B would re-introduce the dependency the hold exists to drop.
# Same unlocked discipline as known_claims above (single writer per node — the
# frame worker — dict writes atomic under the GIL).  Bounded three ways:
# entries older than KNOWN_HOLD_MAX_GAP_S are dropped when that node's next
# frame is processed, feed_gc.prune_stale_stores prunes per hex for a node
# that stopped sending entirely, and a hold is one entry per (node, hex) that
# ever claimed — the same population known_claims is keyed by.
known_track_holds: dict[str, dict[str, dict]] = {}

# ── Claim history: what each claim was, and what the feed drew for it ────────
# known_claims is pruned KNOWN_CLAIMS_STALE_S (120 s) after a hex's last
# claim, which erases exactly the episodes worth replaying ("why did this icon
# freeze?").  services/aircraft_feed.py appends one record per claim the feed
# build sees for the first time — ts, node, hex, residuals, fix age, path
# flags and the feed's decision for that hex — and
# /api/test/mlat-history?kind=claims dumps it.  Bounded twice: records older
# than KNOWN_CLAIM_HISTORY_WINDOW_S are dropped on append, and maxlen caps the
# memory when a synthetic fleet claims faster than the window can age out
# (~20 000 × ~0.6 kB ≈ 12 MB; the route reports how much of the window it
# actually holds).
KNOWN_CLAIM_HISTORY_WINDOW_S = 1800.0
KNOWN_CLAIM_HISTORY_MAX = 20_000
known_claim_history: deque = deque(maxlen=KNOWN_CLAIM_HISTORY_MAX)

# ── Track history: rolling position buffer per aircraft hex ───────────────────
# The TRUE frame.  Everything internal compares against it — the speed gate's
# reference, the arc-motion log, the jump check, routes/test.py's ground-truth
# scoring — so it has to stay the geometry the pipeline actually solved.
track_histories: dict[str, deque] = {}

# ── Track history, public frame: the same trail as a client may see it ────────
# Same keys, same shape, same bound, appended in lockstep with track_histories
# (services/feed_helpers.append_track_history writes both or neither, so index i
# is the same emit in both stores).  Each point was translated by the delta in
# force on ITS OWN frame, which is what makes this store worth keeping rather
# than retro-translating the true trail at serialization time: an arc track's
# emitted position is a boresight crossing — a ray from the receiver — and a
# night of those, served untranslated, intersects at the operator's house
# whatever anchor the map draws.  A hex can be an arc track under one node in
# one frame and a multinode solve in the next, so the trail is only honest if
# each point carries the shift that was true when it was made.
#
# With NODE_FUZZ_MODE=off the two stores hold identical values and serving this
# one is exactly serving the other.
track_histories_public: dict[str, deque] = {}

# ── Last emitted position per hex, for the speed gate ─────────────────────────
# Updated EVERY emit (not deduped) so the gate's dt reflects actual emit cadence
# rather than the dedup'd history.  Without this, a track that sits at the same
# arc midpoint between sparse tracker updates ages the gate's dt to 20–60 s and
# a 20 km mis-association comes out under the 800 m/s threshold.
# Value: [lat, lon, ts]
track_last_emit: dict[str, list] = {}

# ── Gate hold start per hex ───────────────────────────────────────────────────
# The speed / RMS gates suppress a bad arc midpoint by reverting the emitted
# position to track_last_emit.  That reverted value is then written back into
# track_last_emit with a fresh timestamp, which makes both gates *absorbing*:
# once engaged they compare every future midpoint against a frozen reference
# and never release.  Observed on staging: arc tracks pinned for up to 141 s
# while their aircraft flew on, then a 19.6 km teleport on release.
# This records when a hold first engaged so it can be bounded in time — still
# absorbing the single mis-associated frame the gates exist for, without
# turning that into a permanent freeze.
# Value: (ts, lat, lon) captured when the hold engaged — the anchor the held
# position is dead-reckoned from.  Anchoring rather than extrapolating from
# track_last_emit matters: last_emit is rewritten with the dead-reckoned value
# every frame, so coasting off it would compound the offset.
# Key absent when not held.
track_gate_hold: dict[str, tuple[float, float, float]] = {}

# ── Distinct-position log per track, for gs/heading fallback ──────────────────
# Each entry is appended only when the emitted position moves > ARC_MOTION_MIN_M
# from the last logged point.  Used to recover ground speed for single-node
# ellipse-arc tracks without ADS-B: the LM solver alone can't constrain
# velocity from doppler, so track.speed_knots routinely comes back 0-5 kt and
# the aircraft sits frozen on the map between detections.  Arc-midpoint
# displacement between sparse detections is the only real velocity signal we
# have for those tracks.
# Value: list of (lat, lon, ts), capped at TRACK_MOTION_LOG_MAX entries.
track_arc_motion: dict[str, list] = {}

# ── Ground truth trails from fleet_orchestrator ──────────────────────────
ground_truth_trails: dict[str, deque] = {}
ground_truth_meta: dict[str, dict] = {}  # hex → {object_type, is_anomalous}

# ── Chain of Custody ──────────────────────────────────────────────────────────
node_identities: dict[str, NodeIdentity] = {}
chain_entries: dict[str, list[dict]] = {}  # node_id → append-only list
iq_commitments: dict[str, list[dict]] = {}

# ── Anomaly flagging ─────────────────────────────────────────────────────────
anomaly_log: list[dict] = []  # append-only timestamped anomaly events
anomaly_hexes: set[str] = set()  # hex codes currently flagged as anomalous

# ── External ADS-B truth (OpenSky cache) ──────────────────────────────────────
external_adsb_cache: dict[str, dict] = {}

# ── WebSocket broadcast infrastructure ────────────────────────────────────────
from fastapi import WebSocket  # noqa: E402  (deferred to avoid import loops)

ws_clients: set[WebSocket] = set()  # all aircraft (simulated fleet)
ws_live_clients: set[WebSocket] = set()  # real-node-only aircraft (app.retina.fm)
# Per-owner feeds: each authenticated owner connection maps to the set of node
# ids it owns, so broadcast can send a payload filtered to just that owner's
# nodes (true data isolation, not a client-side view filter).
ws_owner_clients: dict[WebSocket, set[str]] = {}
# The whole fleet, unredacted.  Only the per-owner feed and internal/admin
# readers may use it: it still contains nodes whose owners registered them
# private, because the owner filter has to see an entry before it can decide
# the caller owns it.
latest_aircraft_json: dict = {"now": 0, "aircraft": [], "messages": 0}
# The same feed with private nodes' contributions removed
# (services/publication.public_aircraft_payload) — what every unauthenticated
# surface serves.  latest_aircraft_json_bytes is its serialization, so the two
# always agree; the dict form exists for the routes that need to look inside.
latest_aircraft_json_public: dict = {"now": 0, "aircraft": [], "messages": 0}
latest_aircraft_json_bytes: bytes = b'{"now":0,"aircraft":[],"messages":0}'
aircraft_dirty: bool = False
latest_real_aircraft_json_bytes: bytes = b'{"now":0,"aircraft":[],"messages":0}'

# ── Pre-serialized analytics / nodes / overlaps (refreshed by background task)
latest_analytics_bytes: bytes = (
    b'{"nodes":{},"cross_node":{"pair_overlaps":[],"coverage_suggestions":[],"blocked_nodes":[]}}'
)
latest_analytics_real_bytes: bytes = (
    b'{"nodes":{},"cross_node":{"pair_overlaps":[],"coverage_suggestions":[],"blocked_nodes":[]}}'
)
latest_nodes_bytes: bytes = b'{"nodes":{},"connected":0,"total":0,"synthetic":0}'
latest_overlaps_bytes: bytes = b'{"overlaps":[],"registered_nodes":[]}'
# The real nodes alone, over the zones of services/public_overlaps.py.
latest_overlaps_real_bytes: bytes = b'{"overlaps":[],"registered_nodes":[]}'

# ── Async frame queue (TCP → processor) ──────────────────────────────────────
_FRAME_QUEUE_SIZE = int(os.getenv("FRAME_QUEUE_SIZE", "10000"))
# One shard per frame worker: a node's frames always take the same shard and one
# worker drains it, which is what stops two threads mutating a node's tracker at
# once (see core.frame_queue).  main.py starts frame_queue.shard_count workers,
# so this env var is the single source of truth for both numbers.
FRAME_WORKERS = max(1, int(os.getenv("FRAME_WORKERS", "4")))
frame_queue: ShardedFrameQueue = ShardedFrameQueue(maxsize=_FRAME_QUEUE_SIZE, shards=FRAME_WORKERS)

# ── Background multinode solver queue (frame workers → solver threads) ────────
import queue as _stdlib_queue

# Bounded: if solver threads can't keep up, excess candidates are dropped.
_SOLVER_QUEUE_SIZE = int(os.getenv("SOLVER_QUEUE_SIZE", "200"))
solver_queue: _stdlib_queue.Queue = _stdlib_queue.Queue(maxsize=_SOLVER_QUEUE_SIZE)

# Monotonic counter for dropped frames (useful for monitoring)
frames_dropped: int = 0
# Frames the per-node rate limiter refused before they ever reached
# frame_queue (tcp_handler's NODE_FRAME_MIN_INTERVAL_S gate).  A different
# event from frames_dropped, which is queue saturation: this one is the
# pipeline deliberately sampling a node down to ~1 Hz, and a node streaming at
# 22 fps therefore reports a large number here while dropping nothing.  It was
# uncounted, so "how much of a node's evidence does the tracker actually see"
# had no answer at all — the frames_dropped that IS published
# (/api/admin/metrics) says zero throughout.
node_frames_rate_limited: int = 0
frames_processed: int = 0
solver_successes: int = 0
solver_failures: int = 0
# Frames where the backend filled frame["adsb"] itself (ADSB_SEED_MODE=active,
# node reported no list of its own) — see frame_processor.process_one_frame's
# predictive-tagging block.
adsb_seed_frames_autotagged: int = 0
# Frames whose ADS-B positions had to be stamped with receipt time because the
# frame carried no timestamp, or one too far from ours to believe.  A rising
# count means some node's clock is wrong and its positions are being aged
# against ours — see services.feed_helpers.adsb_capture_ts_ms.
adsb_capture_ts_fallback: int = 0
# Known-lane claiming (KNOWN_LANE_MODE) — see services/known_claiming.py.
# made counts every claim recorded (shadow AND binding); contentions the
# subset whose detection also gated against an established dark global's
# projection (claimed anyway, flagged "contested"); bound the detections
# binding mode actually removed from the dark pool.  bound stays zero in
# shadow by construction, so made > 0 with bound == 0 is the shadow-soak
# signature.
known_claims_made: int = 0
known_claim_contentions: int = 0
known_claims_bound: int = 0
# Path-2 candidates dropped because the node cannot see the dead-reckoned
# position of the cached aircraft (outside its beam or beyond its footprint).
known_claims_visibility_rejects: int = 0
# Path-2 candidates dropped because they belong to the other world — a
# synthetic node offered a real aircraft (or a hardware node a simulated
# one).  Sustained nonzero on a hardware-only deployment means mistagged
# entries, not decoys.
known_claims_world_rejects: int = 0
# Claiming-stage exceptions absorbed by frame_processor's fail-open guard.
# Nonzero means the known lane is broken and silently contributing nothing.
known_claims_errors: int = 0
# Node tracks services.node_tracks refused as malformed: one per track, or one
# for a frame whose tracks could not be read at all.  The route validates every
# v1 frame, so nonzero means a malformed frame arrived another way, such as the
# mirror.
node_tracks_errors: int = 0
# Known-track hold (see known_track_holds above and services/known_claiming.py).
# claims counts detections claimed by the hold path — the ones that would have
# fallen into the dark pool as the tags stopped; expired counts hold entries
# dropped for exceeding KNOWN_HOLD_MAX_GAP_S; dropped_disagree counts holds
# discarded because a FRESH ADS-B fix for the same hex contradicted the held
# track (the ghost-lock guard: the hold may outlive the transponder, never
# disagree with it while it is still reporting).
known_hold_claims: int = 0
known_hold_expired: int = 0
known_hold_dropped_disagree: int = 0
# Known-track FOLLOW (services/known_claiming._follow_states): detections
# claimed against the known lane's OWN published position for a hex whose
# transponder has gone stale, on a node that has no hold of its own.  It is
# what stops a node that newly acquires a silent aircraft from feeding the
# dark pool and minting a twin key beside the lane's entry.
known_follow_claims: int = 0
# Known-lane SOLVER (KNOWN_LANE_MODE, services/tasks/known_lane.py).  attempts
# is every claimed hex the lane tried; truth_match / ghost / reanchored /
# no_converge partition those attempts by outcome, and the first three are
# bumped through an f-string on the classifier label, so grepping for them by
# name finds only the read sites.  published counts actual publishes (binding
# only, so it stays zero in shadow), publish_errors the ones that threw, and
# publish_rms_rejected the solves binding would have published but for the
# residual gate, publish_weak_geometry those it withheld because the claim
# set's delay loci barely cross at the aircraft.  solver_report.py's known_lane
# block reads them as a funnel.
known_lane_attempts: int = 0
known_lane_truth_match: int = 0
known_lane_ghost: int = 0
known_lane_reanchored: int = 0
known_lane_no_converge: int = 0
known_lane_published: int = 0
known_lane_publish_errors: int = 0
known_lane_publish_rms_rejected: int = 0
known_lane_publish_weak_geometry: int = 0
# Empirical-coverage calibration from the CLAIM lane (see
# services/known_claiming._calibration_from_claim and services/calibration.py's
# fourth rule).  recorded counts the points actually written; the five rejects
# are the five rules, charged in order, so exactly one of the six is bumped per
# non-hold claim and they sum to the claim count.  Read them as a funnel: a
# recorded count of zero beside a large `immature` is a fleet whose links are
# too short-lived, and one beside a large `contested` is traffic too dense for
# an exclusive attribution — two different problems with the same symptom.
calibration_points_recorded: int = 0
calibration_claims_rejected_hold: int = 0
calibration_claims_rejected_stale_fix: int = 0
calibration_claims_rejected_residual: int = 0
calibration_claims_rejected_contested: int = 0
calibration_claims_rejected_immature: int = 0
# Dark track following (DARK_FOLLOW_MODE) — see services/dark_follow.py.
# targets is a GAUGE (the size of the current pseudo-state list, assigned on
# every rebuild), the other four are since-boot counters.  The funnel reads
# targets -> claims -> inputs -> published, with dropped the guard's own
# tally: a lane with targets but no claims is predicting positions no node
# agrees with, and one with rising dropped is the guard doing its job.
dark_follow_targets: int = 0
dark_follow_claims: int = 0
dark_follow_inputs: int = 0
dark_follow_published: int = 0
dark_follow_dropped: int = 0
# Why the keys that are NOT followed were rejected, one counter per test in
# dark_follow._build_targets, in the order the function applies them.  These
# are KEY-SECONDS, not events: the target list is rebuilt every
# dark_follow._TARGETS_TTL_S (1 s) and every dark key is re-tested on every
# rebuild, so a key that stays ineligible for a minute adds ~60.  They are
# therefore only meaningful against EACH OTHER (which gate is holding the lane
# back) and against dark_follow_targets (the eligible side of the same walk) —
# never against dark_follow_claims/inputs/published, which count events.
#
# WHY THESE EXIST.  The lane had one counter (dropped) and a debug log the
# deployed WARNING-level config never emits, so "why is this aircraft not
# followed?" was unanswerable from the API.  Measured on test: dark aircraft
# whose widest solve is 3 nodes got 0-3 follow solves each against 30-100 for
# 4+-node aircraft, and finding out why took an offline simulation of the
# filter — the 1200 m R floor puts velocity sigma at 150/112/74/51 m/s over
# successive solves, so a 3-node key only clears DARK_FOLLOW_MAX_VEL_SIGMA_MS
# on its fourth solve.  vel_sigma dominating this block is that finding, live.
dark_follow_inelig_cooldown: int = 0
dark_follow_inelig_no_pos: int = 0
dark_follow_inelig_age: int = 0
dark_follow_inelig_min_solves: int = 0
dark_follow_inelig_min_nodes: int = 0
dark_follow_inelig_no_filter: int = 0
dark_follow_inelig_vel_sigma: int = 0
# The over-ceiling key-seconds the manoeuvre reprieve COVERED instead of
# dropping (dark_follow._manoeuvre_reprieve): same units as the block above and
# read beside dark_follow_inelig_vel_sigma, which is now only the over-ceiling
# time no manoeuvre explained.  A turning aircraft's velocity sigma is inflated
# by track_filter's manoeuvre detector on purpose, so dropping on it silenced
# the follow lane exactly in turns — 82% of followed keys went quiet for over
# 8 s in a hard turn against 32% in straight flight, and 52% of shown turns
# re-keyed.  Rising here with vel_sigma falling is the fix working; rising with
# the dark ghost share is the reprieve being too generous.
dark_follow_kept_manoeuvre: int = 0
# Claim-gate widenings refused: one per follow_gates call whose target carried
# a velocity sigma past DARK_FOLLOW_GATE_VEL_SIGMA_CAP_MS, i.e. per gate pair
# computed at the cap rather than at the filter's own (manoeuvre-inflated)
# sigma.  An EVENT counter on the claiming path, not key-seconds: it runs once
# per target per frame, so read it against dark_follow_claims rather than
# against the ineligibility block.  It exists because the reprieve above is
# only safe while the gates stay narrow — a clamp count that is zero while
# kept_manoeuvre climbs means the clamp is not covering the kept keys.
dark_follow_gate_sigma_clamped: int = 0
# The two ways an n=2 follow input is now spared instead of held against the
# key it was predicted from.  Both exist because being withheld for lack of a
# third node is not evidence that the prediction was wrong, and the follow
# guard used to treat it as such: two consecutive rejected follow-solves drop
# the target for 30 s, and with DARK_FOLLOW_N2_ADMIT off an n=2 follow input
# dies at the solver's confirmation gate (outcome n2_unconfirmed) every single
# time.  Measured on the test droplet over 20-minute captures, that made
# `cooldown` the lane's biggest ineligibility bucket by far — 1146-1409
# key-seconds per window from 43-56 target drops, while the bottom-up lane had
# to re-find each dropped aircraft from scratch at a 5-8% publish rate for its
# own n=2 candidates.
#
# n2_withheld counts follow-solve records whose n2_unconfirmed outcome was NOT
# fed to the guard (solve_history._record_solve_history); n2_skipped counts
# follow inputs never built at all because the claim round matched only two
# nodes and the bypass is off (known_lane.run_dark_follow_pass), each of which
# also saves a pool solve that could never have published.  Read them against
# dark_follow_inputs: skipped is the input that no longer happens, withheld the
# verdict that no longer counts.
dark_follow_n2_withheld: int = 0
dark_follow_n2_skipped: int = 0
# Bottom-up dark solves refused at keying because the follow lane owns the key
# they landed on (multinode_identity.multinode_key_decision's "shadowed"
# verdict, binding mode only).  They passed every gate, so they are counted in
# solver_successes too — this is the difference between a success and a
# publication on the dark lane, and the matching rejects.by_reason entry is
# "shadowed_by_follow".
dark_bottomup_shadowed: int = 0
# n=2 solves withheld from the map because their track pairing has not (yet)
# passed the constant-velocity fit.  Counted separately from solver_failures:
# the solve succeeded, it simply has not earned publication, and a real target
# is published as soon as it accumulates the observation span to justify itself.
n2_unconfirmed: int = 0
# n=2 solves admitted PAST that gate because they were anchored onto an
# established dark track (services/dark_follow.py, DARK_FOLLOW_N2_ADMIT).  The
# complement of n2_unconfirmed on the follow lane: measured on the test
# droplet, 165 of 321 n=2 records were rejected as n2_unconfirmed and 86% of
# those sat within 5 km of a real aircraft, 14 per capture of them anchored
# follow inputs whose identity the claim round had already established.  A
# separate counter because this is the one place a pairing is published
# without a constant-velocity fit behind it, so its rate is what says whether
# the bypass is worth the ghost risk.
n2_anchored_admitted: int = 0
# Confirmed n=2 solves published at the constant-velocity fit's position
# instead of the single-epoch LM one (solver._apply_n2_fit_position,
# N2_PUBLISH_FIT_POSITION).  Read against solver_successes for the n=2 lane:
# the shortfall is confirmed pairings whose fit could not be reconstructed on
# this side — association fitted them inline and kept no epochs — and those
# still publish, at the old position.
n2_fit_position_published: int = 0
# Overlap-grid rebuilds triggered by a node's empirical coverage tightening.
# A counter rather than a log line: the server emits WARNING and above, so an
# INFO message about this is invisible in every deployed environment — the same
# trap that hid n2_unconfirmed.  Zero here with populated polygons means the
# constraint is not reaching the grids.
coverage_rebuilds: int = 0
coverage_rebuild_nodes: int = 0
# Nodes whose coverage digest has moved but whose grids are still queued behind
# the per-cycle rebuild budget.  A gauge, not a counter: it is the depth right
# now, and a depth that never returns to zero means the budget is below the
# fleet's trigger rate — constraints are then converging slower than the
# coverage they follow, which no rebuild counter can show.
coverage_rebuild_backlog: int = 0
# How long (s) the node at the front of that queue has been waiting, as of the
# last coverage cycle.  This, not the depth, is what says the budget is too
# small: the drain is FIFO, so a backlog that is growing — or a budget that
# cannot clear the fleet's trigger rate — shows as the front waiting longer
# and longer, while a steady depth whose front turns over every few cycles is
# the budget doing exactly what it was sized for.  Read by health.py.
coverage_rebuild_oldest_wait_s: float = 0.0

# Confirmed tracks withheld from association because their newest REAL
# detection was older than TRACK_MAX_STALE_S at the frame being processed —
# see services/frame_processor.confirmed_track_views.  These are aircraft that
# have left a node's beam and whose track is dead-reckoning toward deletion;
# their last real sample used to reach the solver as a current measurement.
tracks_stale_skipped: int = 0

# Solver inputs whose measurements could not be aligned to a common epoch
# because at least one lacked t_s, doppler_hz, or a node config with fc_hz —
# see services/tasks/solver.align_measurement_epochs.  Counted only when
# SOLVER_EPOCH_ALIGN is on; a nonzero value against solver_successes says how
# much of the fleet is still emitting untimed measurements.
solver_epoch_align_skipped: int = 0

solver_queue_drops: int = 0
# When the solver queue last refused a candidate (time.time(), 0.0 = never),
# and the epochs of the last few hundred refusals.  solver_queue_drops above is
# cumulative for the process lifetime, which is what /api/admin/metrics
# wants; health.py wants to know whether the solver is failing
# to keep up NOW and reads these instead — one candidate dropped in a
# two-minute stall used to hold /api/health at "degraded" until the next
# deploy.  Both are written by record_solver_queue_drop(), never directly.
solver_queue_last_drop_ts: float = 0.0
SOLVER_QUEUE_DROPS_RECENT_MAX = 1000
solver_queue_drops_recent: deque = deque(maxlen=SOLVER_QUEUE_DROPS_RECENT_MAX)

# WebSocket clients whose aircraft-feed send hit the broadcast timeout.  The
# broadcast fans its sends out with asyncio.gather, so a wedged client costs
# one timeout rather than serialising the whole flush behind it — this counter
# is the only place that stall is now visible.  Nonzero and climbing means
# clients are being dropped mid-broadcast; the feed itself is unaffected.
ws_send_timeouts: int = 0

# Solve calls that hit SOLVER_POOL_CALL_TIMEOUT_S waiting on a pool child and
# were retried inline (services/tasks/solver_pool._pool_call).  A
# stuck-but-alive child used to block one of the two solver worker threads for
# the process lifetime with no counter moving anywhere; nonzero here means the
# pool was torn down and rebuilt at least that many times.
solver_pool_timeouts: int = 0
# Queue items discarded unsolved because they aged past _SOLVER_MAX_QUEUE_AGE_S
# waiting for a worker.  Was only a DEBUG log, which staging does not emit —
# the drain-rate collapse behind the August latency incident was invisible in
# every counter (solver_queue_drops stayed 0: the queue never overflowed, it
# just drained too slowly).
solver_stale_drops: int = 0

# Candidates dequeued and skipped because every single-node track they carry
# was already PUBLISHED within _SOLVER_RESOLVE_INTERVAL_S at no fewer nodes
# (see solver.py's _resolve_slot_covered).  Association is per-node and
# rate-limited per node, so one aircraft arrives as one candidate per node
# that can see it; this counts the copies that were never worth solving.  High
# against solver_successes is normal and is the mechanism working — it is
# solver_stale_drops that means work was lost.  Read it against
# solver_successes, not against attempts: while the claim was taken on
# ADMISSION rather than on publication, a rejected candidate blacked out every
# later one sharing a track id and this counter ran at ~2.4x attempts.
solver_resolve_skips: int = 0

# The dark-lane share of the counter above, split out because the two lanes
# read completely differently: an ADS-B-anchored duplicate that is skipped
# costs nothing (the transponder keeps the track alive anyway), while a
# skipped dark candidate may be the only chance that aircraft had of reaching
# the map this window.  Lane is decided by
# displacement_caps._is_dark_solver_input, the same predicate
# solver_report._record_lane falls back to for a record that never got a key —
# and a skip never gets one.
solver_resolve_skips_dark: int = 0

# Candidates the resolve-slot rule would have skipped on width alone but let
# through because every claim blocking them was older than
# _SOLVER_RESOLVE_REFRESH_S and they carry 3+ nodes (solver.py's
# _resolve_slot_state).  These are extra solves bought deliberately: the map
# entry behind such a claim has been dead-reckoning for 6 s or more, and dark
# position error roughly triples across the 12 s window.  Read against
# solver_resolve_skips — the refresh is meant to move a slice of that counter
# here, not to replace it.
solver_resolve_refresh: int = 0

# Pool adoption (solver.py's _adopt_pool_nodes).  A dark candidate solved with
# fewer nodes than the association round paired for it is "eligible"; when the
# extra node's measured delay/Doppler agree with what the narrow solve
# predicts for that node it is adopted and the candidate re-solved wider.
# Live baseline the stage was built against: 72% of published dark solves sit
# below their pool (mean shortfall 2.27 nodes), and 390 of 481 rejected n=2
# candidates had a pool of 3+.  Read widened/eligible as the hit rate and
# nodes_added/widened as the average width bought; rejected counts eligible
# candidates where nothing passed the gates or the wider solve was refused.
solver_adopt_eligible: int = 0
solver_adopt_widened: int = 0
solver_adopt_nodes_added: int = 0
solver_adopt_rejected: int = 0

# Solver inputs and known-lane claim sets that mixed real and synthetic nodes
# and were narrowed to one kind (services/solver_input_purity.py).  Always 0
# in production, which registers no synthetic nodes; on the test droplet the
# rate at which the Greenville fleet and the real nodes were being co-solved.
solver_input_kind_split: int = 0
known_claims_kind_split: int = 0

# The last few hundred resolve-slot skips, with the claims that blocked them.
# Deliberately NOT the solve-history deque: a skip is not a solve outcome, and
# writing one record per skip into mlat_solve_history would evict the real
# records at roughly twice their rate (live: ~1 537 skips per 646 dark
# attempts per 30 min).  Small and separate, read by
# /api/test/solver-stats' resolve_skips block and dumped by
# /api/test/mlat-history?kind=resolve_skips.  ~250 B/entry.
SOLVER_RESOLVE_SKIPS_RECENT_MAX = 500
solver_resolve_skips_recent: deque = deque(maxlen=SOLVER_RESOLVE_SKIPS_RECENT_MAX)

# Multinode entries removed because a later solve shared a source single-node
# track with them AND the spatial/identical-inputs guard in
# multinode_identity._supersession_match agreed they are the same aircraft —
# the age-scaled proximity match in multinode_key_decision having missed.  The
# earlier entry is replaced immediately rather than coexisting with the new one
# until its own 60 s expiry.
mn_superseded: int = 0

# Entries that shared a source single-node track with a new solve but were
# NOT popped, because _supersession_match refused them: dead-reckoned too far
# from the new solve to be the same aircraft, and not an identical-inputs
# merge.  Tracker track ids are genuinely shared between association
# candidates for different aircraft, so this is the counter that says how
# often the shared-id test alone would have destroyed a live neighbour's key.
# Read it against mn_superseded: blocked >> superseded means the shared-id
# signal is mostly noise on this deployment, which is what it was measured to
# be (36 of 44 supersessions popped another aircraft's key before the guard).
mn_superseded_blocked: int = 0

# The subset of mn_superseded_blocked that the altitude half of the gate
# refused on its own — the entry dead-reckoned close enough to be popped, but
# its altitude and the new solve's differed by more than
# _MN_SUPERSEDE_MAX_ALT_DIFF_M.  These are the neighbour-pops proximity alone
# could never see: a bad solve of aircraft B landing on top of aircraft A's
# key, which on the captures this gate was measured against was the dominant
# way a well-covered dark aircraft lost its identity.  Read it against
# mn_superseded_blocked to see how much of the guard's work altitude is doing.
mn_superseded_blocked_alt: int = 0

# Mint-time retirement of coasting dark keys
# (multinode_identity._stale_coast_candidate, gated by MN_STALE_COAST_ENABLED).
# Where mn_superseded above counts entries popped on a SHARED source track id,
# these count the hard-turn re-key that prefilter cannot see: a dark key the
# follow lane dropped mid-turn, left coasting on its frozen pre-turn velocity
# while the fix lane minted a second key for the same aircraft.
#
# mn_stale_coast_retired is the retirements; the other three are mints that
# retired nothing, split by how far the search got, and they are mutually
# exclusive with it and with each other (one bump per minted dark key).
mn_stale_coast_retired: int = 0
# ...a candidate at the right place and age, refused because its altitude and
# the new solve's differ by more than _MN_SUPERSEDE_MAX_ALT_DIFF_M.  Same
# neighbour-pop signature mn_superseded_blocked_alt carries.
mn_stale_coast_blocked_alt: int = 0
# ...a candidate at the right place, age and altitude with NO turn behind it:
# neither a dark_follow drop inside its cooldown nor a live KF manoeuvre
# level.  This is the counter to read before ever loosening the gate — it is
# every retirement proximity alone would have made and this rule refuses.
mn_stale_coast_blocked_evidence: int = 0
# ...and mints with no candidate at all, which is the ordinary case: a genuinely
# new target.  Carried so the other three are read as fractions of the mints
# rather than of nothing.
mn_stale_coast_none: int = 0

# Solves published after node-trimming recovered them from the rms_delay
# gate at n>=4 (see solver.py's _trim_and_resolve).  Counted once per
# publish, not per trim round — this is "how many map markers exist because
# of trimming", not "how many rounds trimming ran".
solver_trimmed: int = 0

# Consensus hypothesis stage (solver.py's _consensus_select /
# retina_geolocator.consensus.select_consensus), gated by
# SOLVER_CONSENSUS_MODE (off/shadow/active; off by default).  selected and
# filtered both count "active" selections that cleared _CONSENSUS_MIN_NODES
# — filtered is the subset of those where at least one input node was
# actually dropped, so selected - filtered is "corroborated but nothing to
# drop".  fallback is every non-acting outcome regardless of mode (an
# exception, an abstain, or too few corroborated nodes) — the unfiltered
# input is used either way.  shadow is "active"'s dry-run twin: consensus
# ran and its selection was recorded, but the LM still saw the unfiltered
# input.
solver_consensus_selected: int = 0
solver_consensus_filtered: int = 0
solver_consensus_fallback: int = 0
solver_consensus_shadow: int = 0

# Delay-and-Doppler cross-check (solver.py's _crosscheck_shadow /
# retina_geolocator.crosscheck.select_crosscheck), gated by
# SOLVER_CROSSCHECK_MODE (off/shadow; off by default).  Every count is of
# what the stage WOULD have done — in shadow mode it changes no solve.  runs
# is every candidate it reached a verdict on, and splits into agreed (three
# or more nodes fit one aircraft on delay and Doppler), uncorroborated (a
# two-node candidate whose agreeing set is too small to count) and
# no_agreement (no three nodes fit).  would_strip and would_adopt are the
# agreed verdicts that leave out one of the candidate's own nodes, or take in
# one of its pool's.  fallback is a candidate the stage could not judge: it
# raised, or declined to (a node listed twice, fewer than three usable
# measurements).
solver_crosscheck_runs: int = 0
solver_crosscheck_agreed: int = 0
solver_crosscheck_would_strip: int = 0
solver_crosscheck_would_adopt: int = 0
solver_crosscheck_uncorroborated: int = 0
solver_crosscheck_no_agreement: int = 0
solver_crosscheck_fallback: int = 0

# Top-down claiming's solver-side honoring (services.tasks.solver's
# multinode_key_decision), gated on the anchor_key field an anchored solver
# input carries — no mode read here, ASSOC_CLAIM_MODE lives entirely in the
# associator; without the field this whole block stays at zero, which is
# what "off" (no field ever set) and "shadow" (claiming computed but no
# anchored input emitted) both look like.  anchored_published is every
# publish that carried an anchor_key regardless of outcome; hits is the
# subset that actually kept the anchor's own key, fallbacks the subset that
# fell through to proximity/mint anyway (e.g. the >6 km displacement check
# in multinode_key_decision tripped) — hits + fallbacks == anchored_published.
solver_anchor_hits: int = 0
solver_anchor_fallbacks: int = 0
solver_anchored_published: int = 0

# Dark-lane KEY DECISIONS: multinode_identity.multinode_key_decision's
# verdicts, counted in the solver's publish path.  Fragmentation is decided in
# that function and nowhere else — solver_successes counts solves and the
# windowed distinct_keys counts the survivors, so neither can say whether a
# dark solve joined an existing track or started a new one.  minted is a key
# birth, proximity is a re-key onto a live entry within its age-scaled gate;
# minted rising against a flat proximity is fragmentation, and the two together
# are every dark decision the proximity gate made.  Anchor hits are in neither
# (solver_anchor_hits already counts those) and the ADS-B lane is excluded
# entirely — it keys off the transponder hex unconditionally and has no
# decision to observe.
solver_key_minted_dark: int = 0
solver_key_proximity_dark: int = 0
# ...and the subset of those proximity re-keys whose matched entry carried a
# LATER measurement epoch than the solve itself (signed dt < 0).  Solves reach
# the keying rule out of measurement order as a matter of course — two dark
# lanes and a multi-worker solver pool — and until _MN_ASSOC_MAX_NEG_DT_S the
# scan skipped those entries outright, so each one became a second key for an
# aircraft that already had one.  This counter is the reclaimed population:
# measured live, 16 of 67 dark mints in 22 min were of exactly this shape.
solver_key_proximity_negdt: int = 0
# Dark re-keys decided by NODE-TRACK CONTINUITY rather than by distance alone
# (multinode_identity.py's TRACK_LINK_AGE_S): a candidate that shared tracker
# track ids with this solve and so outranked a nearer stranger inside the gate,
# or a key the follow lane owns that was joined on
# >= TRACK_LINK_MIN_SHARED_JOIN shared ids.  Kept apart from
# solver_key_proximity_dark so the two rules can be read against each other —
# under the distance-only rule every one of these was either a fresh key for an
# aircraft that already had one or a solve thrown away.
solver_key_tracks: int = 0

# n=2 solver inputs that took their initial-guess altitude from an established
# multi-node dark key instead of the association grid (solver.py's
# _solve_best_altitude_n2 and N2_ALT_INHERIT_KM).  The n=2 solve is exactly
# determined in (x, y) once altitude is pinned, so a key that has already been
# solved at n>=3 knows the altitude far better than a weighted mean over grid
# layers does — this counts how often that inheritance actually fires, and the
# matching per-solve evidence is alt_source="key" on the history records.
solver_n2_alt_inherited: int = 0

# Publishes whose velocity carried the vel_untrusted flag (vz saturated, or
# raw-solve velocity at n<=3) — the denominator is solver_successes.
solver_vel_untrusted_published: int = 0

# FOV_MODE beam-gate instrumentation (services/tasks/solver.py's
# fov_gate_verdict).  shadow-mode-only comparison of today's per-node beam
# verdict against what the learned FOV would have decided: agree covers both
# (pass,pass) and (reject,reject); would_pass is "today rejects, FOV would
# pass" — the radar3 recovery number; would_reject is the opposite direction
# (today passes, FOV would reject — never acted on in shadow, but worth
# knowing about before any active flip).  neg_events is the disappearance
# detector's (analytics_refresh.py) accepted record_negative_event count,
# shadow AND active (it runs in both — see _refresh_missed_detections).  All
# four stay at zero under FOV_MODE=off.
fov_shadow_agree: int = 0
fov_shadow_would_pass: int = 0
fov_shadow_would_reject: int = 0
fov_neg_events: int = 0

# Unhandled exceptions swallowed by the solver worker loop so the thread
# survives.  Nonzero means a solve item crashed past every gate's own
# handling — the 2026-08-08 outage (trail-deque race) killed both workers
# because nothing caught it; now the item is dropped, this counts it, and
# the traceback lands in the log.
solver_worker_errors: int = 0

# Per-reason solver rejection counters.  solver_failures is the aggregate; the
# per-solve reason was only ever logged at DEBUG, which staging does not emit —
# 301 failures in one 66-minute window were unattributable.  One counter per
# reject gate makes the breakdown observable as solver_failures_by_reason in
# /api/admin/metrics.
solver_fail_exception: int = 0
solver_fail_unconverged: int = 0
solver_fail_rms_delay: int = 0
solver_fail_rms_doppler: int = 0
solver_fail_beam: int = 0
solver_fail_displacement: int = 0
# Dark-lane subset of solver_fail_displacement (bumped in addition to it, never
# instead of it — the aggregate keeps its meaning).  Dark solves are judged
# against the wider _MAX_DISPLACEMENT_KM_DARK because their anchor is a 3 km
# grid point rather than an ADS-B fix; this counter is how that cap's effect is
# read live, against the aggregate.
solver_fail_displacement_dark: int = 0

# Position-jump detections (teleporting emits).  Observability only: jumps are
# solver mis-association noise, not target behaviour, so they no longer mark
# tracks anomalous — but a rising rate here still means association regressed.
position_jump_events: int = 0

# Sim ADS-B pushes dropped for a non-transponder hex (e.g. a simulator object
# id standing in for a transponder).  A nonzero value means an outdated fleet
# is still pushing dark aircraft into the ADS-B path — see routes/sim_ingest.
sim_adsb_push_rejected_hex: int = 0

# Solver end-to-end latency (seconds from queue submission to solve completion)
solver_last_latency_s: float = 0.0
solver_total_latency_s: float = 0.0
solver_total_solved: int = 0

# Peak active node count since startup (high-water mark for dropout detection)
peak_connected_nodes: int = 0

# ── Thread safety locks ──────────────────────────────────────────────────────
connected_nodes_lock = threading.Lock()
geo_aircraft_lock = threading.Lock()
anomaly_lock = threading.Lock()
# Guards multinode_tracks.  Every solver worker thread runs the keying block's
# read-modify-write on it, and two associating the same aircraft at once would
# each miss the other's entry and mint two tracks.  The feed build, its GC and
# the Solver Report snapshot under it as well, because iterating while a solver
# inserts raised "dictionary changed size during iteration".  It is held while
# taking multinode_identity._MN_POS_HISTORY_LOCK, track_filter._KF_LOCK,
# anomaly_lock and counters_lock, so none of those may be held while
# acquiring it.
multinode_tracks_lock = threading.Lock()
# Guards solver_last_latency_s / solver_total_latency_s / solver_total_solved
solver_latency_lock = threading.Lock()
# Guards the plain int counters above.  `x += 1` on a module global is
# LOAD/ADD/STORE — solver workers and frame workers were losing updates.
counters_lock = threading.Lock()

# The counter roster, derived from the declarations above rather than restated,
# so that declaring a counter is what enrols it in _reset_for_tests and none can
# be added in one place and forgotten in the other.  A counter is any
# module-level name annotated int or float and declared zero; the annotation
# supplies the zero to restore, which is what keeps the four float counters off
# the int 0 their consumers would then serialise.  The value test is what lets a
# plain int constant live at module level here without the reset clearing it.
_COUNTER_ZEROS: dict[str, int | float] = {
    _n: _t() for _n, _t in __annotations__.items() if _t in (int, float) and globals()[_n] == 0
}


def bump_counter(name: str, n: int = 1) -> None:
    """Thread-safe increment for a module-level int counter."""
    with counters_lock:
        globals()[name] += n


def record_node_frame(node_id: str, at: float) -> None:
    """Record one frame reaching the frame workers, for the starvation check."""
    with node_recent_frames_lock:
        recent = node_recent_frames.get(node_id)
        if recent is None:
            recent = node_recent_frames[node_id] = deque(maxlen=FRAME_STARVATION_MIN_FRAMES)
        recent.append(at)


def recent_node_frames() -> dict[str, tuple[float, ...]]:
    """A snapshot of every node's recent frame times, safe to read off-thread."""
    with node_recent_frames_lock:
        return {node_id: tuple(frames) for node_id, frames in node_recent_frames.items()}


def forget_node_frames(node_id: str) -> None:
    with node_recent_frames_lock:
        node_recent_frames.pop(node_id, None)
    node_heard_since.pop(node_id, None)


def record_solver_queue_drop() -> None:
    """Count one refused solver candidate and stamp when it happened.

    The one path for both enqueue sites (frame_processor's association round
    and known_lane's follow lane), so the lifetime counter and the recency
    record health.py reads cannot disagree.  The deque append is under the
    same lock as the counter so health.py can snapshot it without racing an
    append from a frame worker.
    """
    global solver_queue_last_drop_ts
    now = time.time()
    with counters_lock:
        globals()["solver_queue_drops"] += 1
        solver_queue_last_drop_ts = now
        solver_queue_drops_recent.append(now)


# ── Task health tracking ─────────────────────────────────────────────────────
task_last_success: dict[str, float] = {}  # task_name → last success epoch
task_error_counts: dict[str, int] = defaultdict(int)  # task_name → cumulative errors


def bump_task_error(name: str, n: int = 1) -> None:
    """Thread-safe increment for a task_error_counts entry.

    The bare ``task_error_counts[name] += 1`` this replaces is a
    read-modify-write on a shared dict, and the bump sites run on the event
    loop, the frame workers and the solver threads at once — the same
    lost-update shape bump_counter() exists for.  Reuses counters_lock: the
    two never nest, and the critical section is one dict slot.
    """
    with counters_lock:
        task_error_counts[name] += n


def task_error_snapshot() -> dict[str, int]:
    """Copy of task_error_counts, taken under the bump lock.

    A bare ``dict(task_error_counts)`` on a request thread can raise
    "dictionary changed size during iteration" while a worker inserts a
    first-ever key for its task.
    """
    with counters_lock:
        return dict(task_error_counts)


# ── Accuracy tracking (haversine solver vs ADS-B) ────────────────────────────
# Rolling buffer of {hex, error_km, position_source, ts} samples.
ACCURACY_MAX_SAMPLES = 5000
accuracy_samples: deque = deque(maxlen=ACCURACY_MAX_SAMPLES)

# Pre-serialised accuracy stats (refreshed by background task alongside analytics)
latest_accuracy_bytes: bytes = b"{}"

# ── Per-node missed detections (refreshed every 30 s by analytics refresh) ────
# {node_id: {in_range, detected, missed, miss_rate, missed_aircraft: [...]}}
latest_missed_detections: dict[str, dict] = {}

# Pre-serialised per-node solver verification, {node_id: json bytes}
# (refreshed by background task, one entry per real node)
latest_node_verification_bytes: dict[str, bytes] = {}

# Rolling sample buffer for MLAT (multinode) solver accuracy — one entry per
# matched track per 30-s refresh cycle, for long-term trend monitoring.
MLAT_SAMPLES_MAX = 5000
mlat_samples: deque = deque(maxlen=MLAT_SAMPLES_MAX)

# Pre-serialised rolling MLAT accuracy stats (updated alongside mlat verification)
latest_mlat_accuracy_bytes: bytes = b"{}"

# Pre-serialised MLAT (multinode) solver verification vs ground-truth trails
# Initialised to the full zero-state so dashboard consumers can always access keys
# like n_solves / match_rate_pct before the first background refresh fires.
latest_mlat_verification_bytes: bytes = b'{"n_solves":0,"n_matched":0,"match_rate_pct":0.0,"match_threshold_km":12.0,"position":{"mean_km":0,"median_km":0,"p95_km":0,"max_km":0},"velocity":{"mean_ms":0,"median_ms":0,"p95_ms":0},"altitude":{"mean_m":0,"median_m":0,"p95_m":0},"by_node_count":{},"tracks":[]}'

# Pre-serialised storage stats (refreshed every 5 min by storage_refresh_task)
latest_storage_bytes: bytes = b"{}"

# ── Rate limiter buckets ──────────────────────────────────────────────────────
rate_buckets: dict[str, list] = defaultdict(list)


def _reset_for_tests() -> None:
    """Restore every module-level mutable store to boot state.  Tests only.

    Owned here (not in conftest) so adding a store means updating the module
    that declares it.  conftest's autouse fixture calls this before every
    test; previously it reset 3 of ~50 stores and the rest leaked across
    tests — most dangerously the wall-clock feed caches in frame_processor,
    which handed one test's detection_arcs/ground_truth to the next.
    """
    global aircraft_dirty, latest_aircraft_json, latest_aircraft_json_bytes
    global latest_aircraft_json_public
    global latest_real_aircraft_json_bytes, latest_analytics_bytes
    global latest_analytics_real_bytes, latest_nodes_bytes, latest_overlaps_bytes, latest_overlaps_real_bytes
    global latest_accuracy_bytes
    global latest_mlat_accuracy_bytes, latest_mlat_verification_bytes
    global latest_storage_bytes, simulation_config

    for store in (
        connected_nodes,
        node_pipelines,
        active_geo_aircraft,
        multinode_tracks,
        adsb_aircraft,
        adsb_fixes_by_reporter,
        adsb_fallback,
        known_claims,
        known_track_holds,
        track_histories,
        track_histories_public,
        track_last_emit,
        track_gate_hold,
        track_arc_motion,
        ground_truth_trails,
        ground_truth_meta,
        node_identities,
        chain_entries,
        iq_commitments,
        anomaly_hexes,
        external_adsb_cache,
        ws_clients,
        ws_live_clients,
        ws_owner_clients,
        task_last_success,
        task_error_counts,
        rate_buckets,
        latest_missed_detections,
        node_recent_frames,
        node_heard_since,
        node_reported_state,
    ):
        store.clear()
    anomaly_log.clear()
    track_archive_buffer.clear()
    mlat_solve_history.clear()
    mlat_solve_history_known.clear()
    solver_resolve_skips_recent.clear()
    known_claim_history.clear()
    solver_queue_drops_recent.clear()
    accuracy_samples.clear()
    mlat_samples.clear()
    for q in (frame_queue, solver_queue):
        try:
            while True:
                q.get_nowait()
        except Exception:
            pass

    node_analytics._reset_for_tests()
    node_associator._reset_for_tests()

    aircraft_dirty = False
    latest_aircraft_json = {"now": 0, "aircraft": [], "messages": 0}
    latest_aircraft_json_public = {"now": 0, "aircraft": [], "messages": 0}
    latest_aircraft_json_bytes = b'{"now":0,"aircraft":[],"messages":0}'
    latest_real_aircraft_json_bytes = b'{"now":0,"aircraft":[],"messages":0}'
    latest_analytics_bytes = (
        b'{"nodes":{},"cross_node":{"pair_overlaps":[],"coverage_suggestions":[],"blocked_nodes":[]}}'
    )
    latest_analytics_real_bytes = latest_analytics_bytes
    latest_nodes_bytes = b'{"nodes":{},"connected":0,"total":0,"synthetic":0}'
    latest_overlaps_bytes = b'{"overlaps":[],"registered_nodes":[]}'
    latest_overlaps_real_bytes = latest_overlaps_bytes
    latest_accuracy_bytes = b"{}"
    latest_node_verification_bytes.clear()
    latest_mlat_accuracy_bytes = b"{}"
    latest_mlat_verification_bytes = b"{}"
    latest_storage_bytes = b"{}"
    simulation_config = dict(_SIMULATION_CONFIG_DEFAULTS)

    with counters_lock:
        globals().update(_COUNTER_ZEROS)


# ── Simulation physics config (read by fleet orchestrator, written by UI) ─────

# Hardcoded last-resort fractions.  SIM_FRAC_* env overrides these at boot
# (see _env_frac below), and a restored snapshot overrides that in turn — see
# services/state_snapshot.py for the precedence rule between the last two.
_SIM_FRAC_FALLBACKS: dict = {
    # Anomalies off by default. Raise via PUT /api/simulation/config (or the
    # Physics tab) to turn them back on.
    "frac_anomalous": 0.0,
    # Drones off by default (user call, 2026-08: fixed-wing scene only);
    # raise via the Physics tab / PUT when a drone scenario is wanted.
    "frac_drone": 0.0,
    "frac_dark": 0.15,
}


def _env_frac(name: str, default: float) -> float:
    """Read one 0.0–1.0 spawn fraction from the environment.

    Deployment intent belongs in compose, not in this file: an operator who
    wants dark traffic on staging sets SIM_FRAC_DARK there and every rebuild
    boots into it instead of into the fallbacks above.  A bad value is logged
    and ignored rather than raised — a typo'd env var must not stop the
    backend booting into a working scene.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        v = float(raw)
    except ValueError:
        logging.warning("%s=%r is not a number — falling back to %.2f", name, raw, default)
        return default
    if not (0.0 <= v <= 1.0):
        logging.warning("%s=%r outside 0.0–1.0 — falling back to %.2f", name, raw, default)
        return default
    return v


def _seed_sim_fracs_from_env() -> dict:
    """Build the boot fraction set from SIM_FRAC_*, rejecting an over-100% mix.

    The PUT route enforces sum ≤ 1.0 because commercial traffic is the
    remainder; env has to enforce the same or the world spawns against a
    negative commercial share.  An over-budget env set is refused whole
    rather than partially applied — a half-honoured scene is harder to
    diagnose than one that is loudly ignored.
    """
    seeded = {key: _env_frac(f"SIM_{key.upper()}", fallback) for key, fallback in _SIM_FRAC_FALLBACKS.items()}
    total = sum(seeded.values())
    if total > 1.0:
        logging.error(
            "SIM_FRAC_* sum to %.2f (> 1.0) — ignoring all three, using fallbacks %s",
            total,
            _SIM_FRAC_FALLBACKS,
        )
        return dict(_SIM_FRAC_FALLBACKS)
    return seeded


simulation_config: dict = {
    **_seed_sim_fracs_from_env(),
    # aircraft (commercial) fraction = 1 - sum of above
    #
    # Transponder outages: the fraction of ADS-B-equipped aircraft the
    # simulator takes silent mid-flight (has_adsb stays true, the broadcast
    # stops).  Deliberately NOT part of the frac_* sum above and NOT env-seeded
    # with them: it is a fraction OF the ADS-B population, orthogonal to the
    # spawn-type roll, so folding it into that sum would make a scene with lots
    # of dark traffic silently unable to test outages.  0.0 = off.
    "frac_adsb_outage": 0.0,
    #
    # Live ADS-B seeding: the fleet pulls real aircraft over its metro from
    # adsb.retina.fm into the simulated world and the synthetic nodes echo
    # them (retina_simulation.orchestrator._seed_live_adsb).  frac_live_dark
    # is the share of THOSE aircraft the simulator mirrors without their
    # transponder — outside the frac_* sum for the same reason as the outage
    # knob: it is a fraction of the live population, orthogonal to how the
    # simulator's own spawns are rolled.  live_adsb_enabled pauses the pull
    # (and removes the live aircraft) without a fleet restart.
    "frac_live_dark": 0.15,
    "live_adsb_enabled": True,
    #
    # Deliberately NO defaults for max_range_km / min_aircraft / max_aircraft:
    # the fleet orchestrator applies those keys only when present, falling back
    # to its own deployment env (FLEET_MIN_AIRCRAFT etc.).  Defaults here are a
    # footgun — the whole dict ships on the first poll after boot, so a stale
    # default scale (this dict once said 60-100 aircraft) silently overrode
    # the deployed 20-40.
    #
    # Boot-stamped, not 0.0: the orchestrator applies the fractions only when
    # _updated_at strictly exceeds its last-seen value (which starts at 0.0),
    # so a 0.0 stamp meant these defaults were NEVER pushed — the simulation
    # world silently ran its own constructor defaults (drones 0.10!) until
    # someone touched the Physics tab, and reverted to them on every rebuild.
    "_updated_at": time.time(),
}
_SIMULATION_CONFIG_DEFAULTS: dict = dict(simulation_config)

# The SIM_FRAC_* set this process booted with, recorded so a restored snapshot
# can distinguish "an operator tuned this at runtime" (the snapshot wins, which
# is the whole point of persisting it) from "the deploy changed the intended
# scene" (env wins).  See services/state_snapshot.py:restore_snapshot.
_SIMULATION_ENV_BASELINE: dict = {k: simulation_config[k] for k in _SIM_FRAC_FALLBACKS}
