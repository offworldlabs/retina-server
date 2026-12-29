"""Detection frame processing + aircraft JSON builder.

Contains the synchronous per-frame pipeline that runs in a thread pool
and the combined aircraft.json builder used by the flush task.
"""

import logging
import math
import threading
import time
from collections import defaultdict

from retina_analytics.association import associate_detections_to_adsb
from retina_tracker.track import TrackState

from config.constants import (
    ADSB_VIEW_TAG_FRESH_N,
    ARCHIVE_BATCH_MAX,
    ARCHIVE_BUFFER_FAIL_TTL_S,
    ARCHIVE_FLUSH_INTERVAL_S,
    N2_TRACK_HISTORY_MAX,
    TRACK_MAX_STALE_S,
)
from core import state
from pipeline.passive_radar import PassiveRadarPipeline
from services import node_tracks, probation, probation_evidence, solver_input_purity
from services.geo import (
    valid_latlon,
)
from services.id_utils import normalize_hex_key as _normalize_hex_key
from services.known_claiming import FollowedClaims, claim_known_targets, strip_claimed_detections
from services.node_config import position_status, resolve_altitudes
from services.storage import archive_detections

# ── Archive batching ──────────────────────────────────────────────────────────
# Instead of writing every frame to disk immediately (slow I/O in the hot path),
# collect frames in memory and flush them periodically from a background task.
_archive_buffer: dict[str, list[dict]] = defaultdict(list)
_archive_buffer_lock = threading.Lock()
# Timestamp of the last logged known-lane claiming failure (list so the
# frame workers can rebind it without a global statement); failures are
# counted per-occurrence in known_claims_errors but logged at most 1/min.
_last_claim_error_log = [0.0]
_last_node_tracks_error_log = [0.0]
_last_evidence_error_log = [0.0]
_ARCHIVE_FLUSH_INTERVAL = ARCHIVE_FLUSH_INTERVAL_S
_ARCHIVE_BATCH_MAX = ARCHIVE_BATCH_MAX
# Hard cap on buffer growth when writes fail repeatedly. Beyond this we drop
# the oldest frames to bound memory; data loss is preferable to OOM.
_ARCHIVE_BUFFER_HARD_CAP = ARCHIVE_BATCH_MAX * 2
# One flush per node at a time.  The snapshot → write → truncate cycle is not
# atomic under _archive_buffer_lock (the disk write must happen outside it),
# so two concurrent flushers for the same node — a frame worker hitting the
# batch-max trigger and the background flush task — would both write the same
# N frames (duplicate Parquet rows) and then truncate twice, discarding up to
# N frames that arrived during the first write.
_archive_inflight: set[str] = set()
# node_id → epoch of the first failed write in the current run of failures,
# cleared on the next success.  Read only by _reclaim_dead_archive_buffers;
# guarded by _archive_buffer_lock like the buffer itself.
_archive_fail_since: dict[str, float] = {}


def _flush_archive_node(node_id: str):
    """Write buffered frames for one node to disk in a single call.

    Frames are retained in the buffer until the disk write succeeds — this
    way a transient write failure (disk full, permissions) doesn't silently
    drop data on the floor. The buffer is capped at _ARCHIVE_BUFFER_HARD_CAP
    to prevent unbounded growth if the disk stays unhealthy.
    """
    with _archive_buffer_lock:
        if node_id in _archive_inflight:
            # Another thread is mid-cycle for this node; its truncation
            # accounts exactly for the frames it wrote, and ours will be
            # picked up by the next flush.
            return
        _archive_inflight.add(node_id)
        frames = list(_archive_buffer.get(node_id, []))
    if not frames:
        with _archive_buffer_lock:
            _archive_inflight.discard(node_id)
        return
    try:
        archive_detections(node_id, frames)
    except Exception:
        # Write failed — keep frames buffered for the next cycle, but enforce
        # a memory cap so a sustained outage can't OOM the process.
        with _archive_buffer_lock:
            _archive_inflight.discard(node_id)
            _archive_fail_since.setdefault(node_id, time.time())
            buf = _archive_buffer.get(node_id, [])
            if len(buf) > _ARCHIVE_BUFFER_HARD_CAP:
                dropped = len(buf) - _ARCHIVE_BUFFER_HARD_CAP
                _archive_buffer[node_id] = buf[-_ARCHIVE_BUFFER_HARD_CAP:]
                logging.warning(
                    "Archive flush failing for %s; dropped %d oldest frames (buffer capped at %d)",
                    node_id,
                    dropped,
                    _ARCHIVE_BUFFER_HARD_CAP,
                )
            else:
                logging.warning(
                    "Archive flush failed for %s (%d frames retained)",
                    node_id,
                    len(buf),
                )
        return
    # Write succeeded — drop the prefix we just persisted, keeping any frames
    # that arrived during the write (which were appended after our snapshot).
    n_written = len(frames)
    with _archive_buffer_lock:
        _archive_inflight.discard(node_id)
        _archive_fail_since.pop(node_id, None)
        buf = _archive_buffer.get(node_id, [])
        remaining = buf[n_written:]
        if remaining:
            _archive_buffer[node_id] = remaining
        else:
            _archive_buffer.pop(node_id, None)


def _reclaim_dead_archive_buffers() -> None:
    """Abandon buffers for departed nodes whose writes keep failing.

    A buffer key is popped only on a *successful* write that leaves nothing
    behind (see the tail of _flush_archive_node), so a node that departs while
    its buffer is non-empty and its writes are failing pins up to
    _ARCHIVE_BUFFER_HARD_CAP frames for the process lifetime — and
    flush_all_archive_buffers retries it on every cycle, forever.  Bounded per
    node, unbounded in node count across a long uptime with node churn.

    Both conditions are required.  Retain-on-failure is deliberate (a
    transient disk-full must not drop data), so a node that is still connected
    keeps its frames however long the outage lasts; only a node that has left
    connected_nodes AND has been failing for ARCHIVE_BUFFER_FAIL_TTL_S is given
    up on.  The two locks are taken in sequence, never nested — this runs on
    the archive-flush executor thread while frame workers hold the buffer lock.
    """
    now = time.time()
    with _archive_buffer_lock:
        expired = [nid for nid, since in _archive_fail_since.items() if now - since > ARCHIVE_BUFFER_FAIL_TTL_S]
    if not expired:
        return
    with state.connected_nodes_lock:
        live = set(state.connected_nodes)
    with _archive_buffer_lock:
        for nid in expired:
            if nid in live or nid in _archive_inflight:
                continue
            dropped = len(_archive_buffer.pop(nid, []))
            failing_for = now - _archive_fail_since.pop(nid, now)
            logging.warning(
                "Abandoning archive buffer for departed node %s after %.0fs of failed writes (%d frames dropped)",
                nid,
                failing_for,
                dropped,
            )


def flush_all_archive_buffers():
    """Flush every node's buffered frames. Called from the background task."""
    with _archive_buffer_lock:
        node_ids = list(_archive_buffer.keys())
    for nid in node_ids:
        _flush_archive_node(nid)
    _reclaim_dead_archive_buffers()


# ── Helpers ───────────────────────────────────────────────────────────────────

# Re-exported for existing importers; the definition moved to id_utils so
# modules that must not import frame_processor (tcp_handler) can share it.
normalize_hex_key = _normalize_hex_key


def _reset_for_tests() -> None:
    """Restore this module's private state to boot values.  Tests only.

    Covers only what this module still owns after the feed split — the
    archive buffer and the profiling accumulators.  The feed caches, gates
    and helpers have their own hooks (services.aircraft_feed,
    services.track_gates, services.feed_helpers), all called by conftest.
    """
    global _prof_cpu, _prof_wall, _prof_n
    global _prof_analytics, _prof_assoc, _prof_known, _prof_pipeline, _prof_archive
    with _archive_buffer_lock:
        _archive_buffer.clear()
        _archive_inflight.clear()
        _archive_fail_since.clear()
    with _prof_lock:
        _prof_cpu = _prof_wall = 0.0
        _prof_analytics = _prof_assoc = _prof_known = _prof_pipeline = _prof_archive = 0.0
        _prof_n = 0


# ── Node configs helper ──────────────────────────────────────────────────────


def _solver_input_node_ids(s_in: dict) -> set[str]:
    """The node ids a solver input can reach.

    Its measurements, plus the pool's spare ones: _adopt_pool_nodes re-solves
    with those once the first solve vouches for them, so a config missing for
    one is silently dropped by the epoch alignment and the solver's NodeSetups.
    """
    return {m.get("node_id") for m in (s_in.get("measurements") or ())} | {
        m.get("node_id") for m in (s_in.get("pool_measurements") or ())
    }


def get_node_configs(wanted: set[str] | None = None) -> dict[str, dict]:
    """Every *placed* connected node's config, altitudes resolved.

    The solver's snapshot, and the placement gate for everything drawn from
    it: an unplaced node has no geometry to solve against, so membership here
    means the node can be solved with and a consumer needs no check of its
    own.  Gated here rather than at each of them because the snapshot is the
    one place that knows, and a consumer testing `nid in node_cfgs` reads as
    though it already had (see known_lane's dark-follow claim filter).

    Altitudes are resolved because retina_geolocator multiplies one by a metre
    conversion as soon as it is handed it, so a null must not reach it.  That
    is a copy per node, so `wanted` narrows it to the ids a caller can use;
    the default is the whole placed fleet.
    """
    configs = {}
    with state.connected_nodes_lock:
        snapshot = list(state.connected_nodes.items())
    for nid, info in snapshot:
        if wanted is not None and nid not in wanted:
            continue
        cfg = info.get("config")
        # missing_tx is placed enough: the range circle and the bearing wedge
        # are both about the receiver, and the bistatic paths test the
        # transmitter separately.
        if cfg and position_status(cfg) in ("positioned", "missing_tx"):
            configs[nid] = resolve_altitudes(cfg)
    return configs


def configs_for_solver_input(node_cfgs: dict[str, dict], s_in: dict) -> dict[str, dict]:
    """The subset of ``node_cfgs`` a solver input can actually reach.

    The solver runs in a *spawn* process pool, so everything queued with an
    input is pickled and shipped to a child on every call — and the fleet is
    58 nodes while a candidate carries 2-8 measurements.  Sending the whole
    set meant ~50 configs per solve that no code path could look at.

    Nothing downstream needs the rest.  The solver builds NodeSetups from the
    measurements only; trimming and consensus both narrow that set further
    (_filter_s_in_to_nodes) and never widen it; the beam gate iterates the
    result's contributing_node_ids, which are measurement node ids by
    construction; and cv_epochs is built from the same matched nodes as the
    measurements in all three input shapes association emits.  The known lane
    is unaffected — it fetches its own configs (known_lane.run_known_lane_pass)
    rather than reusing what was queued here.
    """
    # The pool's spare measurements are the one thing downstream that CAN
    # widen the set, which is why _solver_input_node_ids counts them: measured
    # live, omitting them left 120 of 309 "widened" candidates solving on their
    # original two nodes.  A pool is 0-6 extra configs, not 50.
    wanted = _solver_input_node_ids(s_in)
    return {nid: cfg for nid, cfg in node_cfgs.items() if nid in wanted}


# ── Per-node pipeline factory ─────────────────────────────────────────────────


def get_or_create_node_pipeline(
    node_id: str,
    default_pipeline: PassiveRadarPipeline,
) -> PassiveRadarPipeline | None:
    """The node's own pipeline, built from its config and cached from then on.

    None for a node this server cannot place: solving its frames against
    default_pipeline's fixed geometry would geolocate them at somebody else's
    receiver and illuminator and publish them under this node's id.
    """
    pipeline = state.node_pipelines.get(node_id)
    if pipeline is not None:
        return pipeline

    # Canonical: every config in connected_nodes goes in through
    # services.node_config.canonical_config, so a placed node has four float
    # coordinates.
    cfg = state.connected_nodes.get(node_id, {}).get("config", {})
    if position_status(cfg) == "positioned":
        # Altitude is resolved here, at the boundary, because passive_radar
        # subscripts it and converts it to metres.  After the placement test,
        # not before: only this branch caches anything, so an unplaced node
        # reaches this line on every frame it ever sends, and the copy would
        # be thrown away every time.
        cfg = resolve_altitudes(cfg)
        pipeline_cfg = {
            "node_id": node_id,
            "Fs": cfg.get("fs_hz", cfg.get("Fs", 2_000_000)),
            "FC": cfg.get("fc_hz", cfg.get("FC", 195_000_000)),
            "rx_lat": cfg["rx_lat"],
            "rx_lon": cfg["rx_lon"],
            "rx_alt_ft": cfg["rx_alt_ft"],
            "tx_lat": cfg["tx_lat"],
            "tx_lon": cfg["tx_lon"],
            "tx_alt_ft": cfg["tx_alt_ft"],
            "doppler_min": cfg.get("doppler_min", -300),
            "doppler_max": cfg.get("doppler_max", 300),
            "min_doppler": cfg.get("min_doppler", 15),
            # Beam/range geometry: track_gates builds display arcs from
            # pipeline.config, so dropping these regressed every node with a
            # non-broadside azimuth to a default 41-degree broadside wedge
            # (12 of 15 fleet nodes; up to 178 degrees off) — arcs clipped to
            # the wrong sector or suppressed outright.
            "beam_azimuth_deg": cfg.get("beam_azimuth_deg"),
            "beam_width_deg": cfg.get("beam_width_deg"),
            "max_range_km": cfg.get("max_range_km"),
            "max_bistatic_range_km": cfg.get("max_bistatic_range_km"),
        }
        pipeline = PassiveRadarPipeline(pipeline_cfg)
        state.node_pipelines[node_id] = pipeline
        return pipeline

    return None


# ── Per-frame processing (runs in thread pool) ───────────────────────────────

# Lightweight profiling: track thread-CPU vs wall-clock to distinguish
# actual work from GIL-wait.  Logs every 1000 frames (~45 s at 22 fps).
# Guarded by _prof_lock: up to FRAME_WORKERS threads run process_one_frame
# concurrently, and unlocked `+=` on these lost updates — _prof_n
# undercounted, inflating every per-frame millisecond in the PERF line.
_prof_lock = threading.Lock()
_prof_cpu = 0.0
_prof_wall = 0.0
_prof_n = 0
# Sub-phase accumulators (thread CPU time).  Disjoint by construction — every
# one measures a region no other one covers, so their sum is comparable with
# cpu=.  `known` used to be inside `pipeline`, which made the known lane's cost
# invisible: a stage that runs for every frame every node sends was reported
# only as part of the tracker's number.
_prof_analytics = 0.0
_prof_assoc = 0.0
_prof_known = 0.0
_prof_pipeline = 0.0
_prof_archive = 0.0


def _view_adsb_hex(track, hist) -> str | None:
    """The ADS-B hex this view should export as its seeding tag, or None.

    Each rule below independently forces None — fail toward dark on any
    doubt, the same discipline ADSB_SEED_MODE applies everywhere else:

    - zero or more than one distinct hex across hist's "adsb" entries
      (never tagged, or mid-window ambiguity/swap) → None;
    - track.adsb_hex set and disagreeing with that hex → None (the
      tracker's own identity call overrides a stale/short-lived detection
      tag);
    - none of the newest ADSB_VIEW_TAG_FRESH_N entries carries a tag → None
      (see ADSB_VIEW_TAG_FRESH_N's identity-swap rationale in
      config.constants — a single untagged newest frame is a receiver
      hiccup, N consecutive is the swap signature).

    hist is get_recent_detections output, oldest-first; each entry's
    "adsb" key is a dict (node/backend-correlated) or None.
    """
    hexes = {
        normalize_hex_key(h["adsb"]["hex"]) for h in hist if isinstance(h.get("adsb"), dict) and h["adsb"].get("hex")
    }
    if len(hexes) != 1:
        return None
    hexn = next(iter(hexes))
    if track.adsb_hex and normalize_hex_key(track.adsb_hex) != hexn:
        return None
    if not any(isinstance(h.get("adsb"), dict) and h["adsb"].get("hex") for h in hist[-ADSB_VIEW_TAG_FRESH_N:]):
        return None
    return hexn


def confirmed_track_views(
    tracker,
    history_n: int = N2_TRACK_HISTORY_MAX,
    now_ts_ms: int | None = None,
) -> list[dict]:
    """A tracker's confirmed tracks, in the shape submit_tracks takes.

    TENTATIVE tracks are excluded, the same filter the arc builder applies: they
    have too little history to fit and may yet be deleted, and admitting them
    would put the clutter rejection back onto the association layer, which is
    most of what track-level association buys.  COASTING is kept for the same
    reason arcs keep it — at 22 fps a single missed frame flips ACTIVE →
    COASTING and the next flips it back.

    But COASTING is kept only while its newest REAL detection is fresh.  What
    travels downstream is ``history[-1]``, and association hands that sample to
    the solver as the node's current measurement — so a track coasting toward
    its N_DELETE deletion point contributes a delay from wherever the aircraft
    was several seconds ago.  That is the out-of-cone node the rms trim then
    has to discard (see TRACK_MAX_STALE_S).  The staleness test reads
    ``hist[-1]["timestamp"]`` rather than the track's coast count because
    get_recent_detections returns only ASSOCIATED samples — mark_missed appends
    None to ``history["measurements"]`` and the reverse scan skips those — so
    that timestamp IS the last real detection's, exactly the honest signal,
    while n_missed only counts frames the node happened to process.  Compared
    against *now_ts_ms*, the frame timestamp being processed, never wall clock:
    the fleet replays and backfills, and a filter keyed on wall clock would
    silently empty every view in those runs.  Skipped when the caller supplies
    no frame time, or when TRACK_MAX_STALE_S is 0.

    Shared with scripts/association_bench.py (which carried a near-verbatim
    copy) so the bench feeds association exactly what production does.
    """
    max_stale_ms = TRACK_MAX_STALE_S * 1000.0 if now_ts_ms is not None else 0.0
    views = []
    for tr in tracker.tracks:
        if tr.state_status == TrackState.TENTATIVE:
            continue
        hist = tr.get_recent_detections(history_n)
        if len(hist) < 2:
            continue
        if max_stale_ms > 0 and (now_ts_ms - hist[-1]["timestamp"]) > max_stale_ms:
            state.bump_counter("tracks_stale_skipped")
            continue
        views.append(
            {
                "track_id": tr.id or f"tmp-{id(tr)}",
                "history": [
                    {
                        "t_s": h["timestamp"] / 1000.0,
                        "delay_us": h["delay"],
                        "doppler_hz": h["doppler"],
                        "snr": h["snr"],
                    }
                    for h in hist
                ],
                "adsb_hex": _view_adsb_hex(tr, hist),
            }
        )
    return views


def _node_track_views(pipeline: PassiveRadarPipeline, now_ts_ms: int | None = None) -> list[dict]:
    return confirmed_track_views(pipeline.tracker, now_ts_ms=now_ts_ms)


def process_one_frame(node_id: str, frame: dict, default_pipeline: PassiveRadarPipeline):
    """CPU-heavy frame processing — never runs on the event loop."""
    global _prof_cpu, _prof_wall, _prof_n
    global _prof_analytics, _prof_assoc, _prof_known, _prof_pipeline, _prof_archive
    _t0_wall = time.monotonic()
    _t0_cpu = time.thread_time()

    state.record_node_frame(node_id, time.time())
    _t1 = time.thread_time()
    state.node_analytics.record_detection_frame(node_id, frame)
    _d_analytics = time.thread_time() - _t1

    # A node on probation feeds its own analytics and tracker and nothing else:
    # no claiming, association, solver input, shared ADS-B cache or archive.
    _probation = probation.in_probation(node_id)
    if _probation:
        # Counted against the server's own ADS-B, for the administrator who
        # decides about the node and nobody else.  Fail open, as claiming does
        # below: the node's tracker gets the frame whatever happens here.
        try:
            probation_evidence.observe(node_id, frame)
        except Exception:
            now = time.time()
            if now - _last_evidence_error_log[0] > 60:
                _last_evidence_error_log[0] = now
                logging.exception("probation evidence: could not count a frame from %s", node_id)

    # The node's own tracker runs first now.  Association used to see the raw
    # detection frame, which at n=2 is untestable — two nodes give 4
    # measurements against 6 unknowns, so a cross pairing between two real
    # aircraft leaves the same zero residual a real target does.  Pairing
    # *confirmed tracks* instead removes clutter before association (M-of-N),
    # collapses the candidate count from Na x Nb detections to Ta x Tb tracks,
    # and supplies the time history the constant-velocity fit needs.
    _t3 = time.thread_time()
    # Known-target claiming (KNOWN_LANE_MODE) — the identity-first stage.
    # Runs BEFORE the seeding block below so a node-supplied frame["adsb"]
    # is still distinguishable from anything the backend attaches, and
    # BEFORE the tracker so binding mode can keep claimed detections out of
    # the dark lane entirely (the tracker is the dark pool's front door —
    # a detection it never sees cannot become a tracklet, cannot pair, and
    # cannot cross-pair into a phantom solve).  _pframe is what the dark
    # lane processes from here down; the original frame is untouched, so
    # the archive and the ADS-B cache extraction below still see everything
    # the node sent.  Dark track following (DARK_FOLLOW_MODE) rides the same
    # stage — it claims what the ADS-B paths leave, so it cannot run without
    # them, which is why it is gated on KNOWN_LANE_MODE too.
    _pframe = frame
    _strip: set[int] = set()
    # Out here for the archive stamp below: its outcomes stand whether claiming
    # ran, was skipped, or raised partway.
    _followed = FollowedClaims()
    if not _probation and state.KNOWN_LANE_MODE != "off" and frame.get("delay"):
        # Fail open: the known lane is an overlay on the dark lane, and in
        # shadow mode especially it must be unable to cost a frame.  Before
        # this guard, one ADS-B record with alt_baro="ground" threw here and
        # took every frame down with it until the record aged out.
        try:
            # Two lanes claim here, with independent binding modes, so the
            # strip is computed as one union and applied once: strip_claimed_
            # detections re-bases the indices it keeps, and a second strip
            # against the first's output would delete the wrong detections.
            _claimed = claim_known_targets(node_id, frame, follow_claimed=_followed)
            _bound: set[int] = set()
            if _claimed and state.KNOWN_LANE_MODE == "binding":
                _bound |= _claimed
                state.bump_counter("known_claims_bound", len(_claimed))
            if _followed and state.DARK_FOLLOW_MODE == "binding":
                _bound |= _followed
            if _bound:
                _pframe = strip_claimed_detections(frame, _bound)
            # Only once the strip has happened: a failure above leaves the dark
            # lane the whole frame, and the node's tracks with it.
            _strip = _bound
        except Exception:
            state.bump_counter("known_claims_errors")
            now = time.time()
            if now - _last_claim_error_log[0] > 60:
                _last_claim_error_log[0] = now
                logging.exception("known-lane claiming failed; frame continues on the dark lane")
    # Its own PERF bucket: the block above is a per-frame, per-node stage whose
    # cost scales with the live ADS-B cache, and folding it into `pipeline`
    # attributed it to the tracker.  Subtracted from _d_pipeline below so the
    # two stay disjoint.
    _d_known = time.thread_time() - _t3
    # The node's own tracks, filed from the frame as the node sent it: a hit
    # indexes these arrays, which the strip above renumbered in _pframe and the
    # seeding below can tag.  The strip set tells the store which hits the dark
    # lane must not see.  A frame without tracks goes too, so a node whose
    # tracker stops ages out of the store.  Fail open, as the known lane does: a
    # mirrored frame reaches here untyped, and a malformed track must not cost
    # the frame its detections.
    try:
        refused = node_tracks.store.ingest(node_id, frame, claimed=_strip)
    except Exception:
        refused = 1
        now = time.time()
        if now - _last_node_tracks_error_log[0] > 60:
            _last_node_tracks_error_log[0] = now
            logging.exception("node tracks: could not file the tracks of a frame from %s", node_id)
    if refused:
        state.bump_counter("node_tracks_errors", refused)
    # Predictive ADS-B tagging for a node with no receiver of its own.
    # Never overwrites a node-provided list — the node's own correlation is
    # authoritative, and an absent list is the only case where the backend
    # fills in.  Active-only: attaching feeds the tracker's own ADS-B
    # association directly, so there is no inert way to shadow this.
    if state.ADSB_SEED_MODE == "active" and not _pframe.get("adsb"):
        _geo = state.node_associator.node_geometries.get(node_id)
        # A geometry exists even for a node this server cannot place (see
        # get_or_create_node_pipeline's docstring), so presence alone is not
        # enough; the node must also be positioned.
        _cfg = state.node_associator.node_configs.get(node_id, {})
        if _geo is not None and position_status(_cfg) == "positioned":
            # Own-world states only: this is a cache-wide assignment for a
            # node with no receiver, so every other-world entry is a decoy
            # its detections can bind to on a delay/Doppler coincidence —
            # the same failure known_claiming's world gate closes.  The lib
            # call is node-agnostic, so the filter lives here with the node
            # context.  Untagged states pass, matching the gates elsewhere.
            _nw = state.node_world(node_id)
            _states = {h: s for h, s in state._adsb_for_seeding().items() if s.get("world") in (None, _nw)}
            _tags = associate_detections_to_adsb(
                _geo,
                _pframe.get("delay", []),
                _pframe.get("doppler", []),
                _states,
                _pframe.get("timestamp", 0),
            )
            if _tags is not None:
                _pframe["adsb"] = _tags
                state.bump_counter("adsb_seed_frames_autotagged")
    # None for a node this server cannot place (see get_or_create_node_pipeline):
    # its frame is still counted above by record_detection_frame, but it is
    # not geolocated, tracked, associated or handed to the solver: there is
    # no geometry to place any of that against.
    pipeline = get_or_create_node_pipeline(node_id, default_pipeline)
    if pipeline is not None:
        # The node's first frame with tracks cuts its pipeline over: from here
        # on its own tracks stand where the in-process tracker was.  A pipeline
        # rebuilt on a configuration change is cut over again by the next one.
        if (
            state.NODE_TRACKS_MODE == "live"
            and node_tracks.tracker_run(frame) is not None
            and not isinstance(pipeline.tracker, node_tracks.NodeTracker)
        ):
            pipeline.tracker = node_tracks.NodeTracker(node_id, pipeline.event_writer)
            logging.info("node tracks: %s now tracks on its own tracker", node_id)
        pipeline.process_frame(_pframe)
    _d_pipeline = time.thread_time() - _t3 - _d_known

    _t2 = time.thread_time()
    if pipeline is not None:
        _ts_ms_assoc = frame.get("timestamp", 0)
        # Track-level association.  The detection-level path it replaced now lives
        # in retina_analytics.detection_association, reachable only from the
        # offline bench, which keeps it as the A/B baseline.
        _track_views = _node_track_views(pipeline, _ts_ms_assoc or None)
        # Feed the per-node distinct-track counters — total_tracks /
        # geolocated_tracks were exported (and read by the admin API) but never
        # written anywhere.
        state.node_analytics.record_node_tracks(
            node_id,
            (v["track_id"] for v in _track_views),
            list(pipeline.geolocated_tracks.keys()),
        )
    if pipeline is not None and not _probation:
        round_ = state.node_associator.submit_tracks_round(
            node_id,
            _track_views,
            _ts_ms_assoc,
        )
        # anchored_inputs (top-down claiming, ASSOC_CLAIM_MODE=active) and
        # adsb_inputs (ADS-B seeding, ADSB_SEED_MODE=active) are already in
        # solver-input shape — see _claim_round / _adsb_seed_round — so they
        # join the bottom-up pairs' formatted output directly.  Both empty in
        # off/shadow mode.
        solver_inputs = (
            (state.node_associator.format_track_pairs_for_solver(round_.pairs) if round_.pairs else [])
            + round_.anchored_inputs
            + round_.adsb_inputs
        )
        # One node kind per solve: a candidate that pairs real hardware with
        # the synthetic fleet is cut to one kind here, before anything is
        # queued (services/solver_input_purity.py has the why).
        solver_inputs = [
            s_one for s_one in (solver_input_purity.restrict_solver_input(s) for s in solver_inputs) if s_one
        ]
        if solver_inputs:
            # Only what these inputs name: the snapshot copies a config per
            # node, and the fleet is far larger than any one candidate.
            node_cfgs = get_node_configs(set().union(*(_solver_input_node_ids(s) for s in solver_inputs)))
            for s_in in solver_inputs:
                if s_in["n_nodes"] < 2:
                    continue
                # A node sent back to probation can leave tracks in the
                # associator that another node's round still pairs with.
                if any(probation.in_probation(nid) for nid in _solver_input_node_ids(s_in)):
                    continue
                try:
                    state.solver_queue.put_nowait((s_in, configs_for_solver_input(node_cfgs, s_in), time.time()))
                except Exception:
                    state.record_solver_queue_drop()
                    if state.solver_queue_drops % 100 == 1:
                        logging.warning(
                            "Solver queue full — dropped %d candidates total",
                            state.solver_queue_drops,
                        )
                        from services.alerting import send_alert

                        send_alert(
                            "solver_queue_drops",
                            f"Solver queue full — {state.solver_queue_drops} candidates dropped",
                            {"total_drops": state.solver_queue_drops},
                        )
    _d_assoc = time.thread_time() - _t2

    # ADS-B extraction.  TCP frames carry an `adsb` list, and since contract
    # 1.5.0 so does a v1 frame from a node that sends its correlation with the
    # position (node_pipeline.pipeline_frame files the tags in this same shape);
    # a hex-only v1 frame and the legacy radar routes carry no list at all.
    # _apply_synthetic_adsb has already read it for its own purposes without
    # consuming it, so these positions are stored again here, where the
    # verification and accuracy pipelines can reference them.
    _adsb_list = None if _probation else frame.get("adsb")
    if _adsb_list:
        _recv_s = time.time()
        _ts_ms = adsb_capture_ts_ms(frame, _recv_s)
        _recv_ms = int(_recv_s * 1000)
        # Same world stamp the TCP fast-path applies — a real node's list is
        # real traffic, a test frame's is simulated; claiming keys on it.
        _world = state.node_world(node_id)
        for _ae in _adsb_list:
            if not isinstance(_ae, dict):
                continue
            # Normalised for the same reason as the sim ingest path: readers
            # that dedupe/cross-reference lowercase the key first.
            _hex = normalize_hex_key(_ae.get("hex") or _ae.get("icao"))
            _lat = _ae.get("lat")
            _lon = _ae.get("lon")
            if not _hex or not valid_latlon(_lat, _lon):
                continue
            if not math.isfinite(_lat) or not math.isfinite(_lon):
                continue
            _rec = {
                "hex": _hex,
                "flight": _ae.get("flight", ""),
                "lat": _lat,
                "lon": _lon,
                "alt_baro": _ae.get("alt_baro", 0),
                "gs": _ae.get("gs", 0),
                "track": _ae.get("track", 0),
                "last_seen_ms": _ts_ms,
                "recv_ms": _recv_ms,  # server clock; see the TCP path
                "world": _world,
            }
            # Derived once here, not per read — see state.adsb_derived_fields.
            # Published only after it is complete: readers snapshot unlocked.
            _rec.update(state.adsb_derived_fields(_rec))
            adsb_store(_hex, _rec, node_id)
        state.aircraft_dirty = True

    # Time the archive append + conditional flush — the phase that actually
    # hits disk.  This timer used to wrap an empty region (its body had moved
    # to analytics_refresh_task) and printed save=0.0 forever.
    _t4 = time.thread_time()
    if not _probation:
        # This late so nothing above ever reads it, and even when empty: a raw
        # frame is a node's own dict, and only the server's outcomes may be
        # archived.  Keyed by int, so it must never reach orjson as it stands.
        frame["_claims"] = _followed.outcomes
        with _archive_buffer_lock:
            _archive_buffer[node_id].append(frame)
            _should_flush = len(_archive_buffer[node_id]) >= _ARCHIVE_BATCH_MAX
        if _should_flush:
            _flush_archive_node(node_id)
    _d_archive = time.thread_time() - _t4

    _dt_cpu = time.thread_time() - _t0_cpu
    _dt_wall = time.monotonic() - _t0_wall
    # One locked update per frame; log fields are snapshotted under the same
    # lock so the printed averages are self-consistent.
    with _prof_lock:
        _prof_cpu += _dt_cpu
        _prof_wall += _dt_wall
        _prof_analytics += _d_analytics
        _prof_assoc += _d_assoc
        _prof_known += _d_known
        _prof_pipeline += _d_pipeline
        _prof_archive += _d_archive
        _prof_n += 1
        _log_now = _prof_n % 1000 == 0
        if _log_now:
            _ac = _prof_cpu / _prof_n * 1000
            _aw = _prof_wall / _prof_n * 1000
            _idle = (1 - _ac / _aw) * 100 if _aw > 0 else 0
            _a_an = _prof_analytics / _prof_n * 1000
            _a_as = _prof_assoc / _prof_n * 1000
            _a_kn = _prof_known / _prof_n * 1000
            _a_pp = _prof_pipeline / _prof_n * 1000
            _a_sv = _prof_archive / _prof_n * 1000
            _n_snap = _prof_n
    if _log_now:
        logging.warning(
            "PERF: %d frames  cpu=%.1f wall=%.1f idle%%=%.0f  "
            "[analytics=%.1f assoc=%.1f known=%.1f pipeline=%.1f archive=%.1f]ms",
            _n_snap,
            _ac,
            _aw,
            _idle,
            _a_an,
            _a_as,
            _a_kn,
            _a_pp,
            _a_sv,
        )


# ── Back-compat re-exports ────────────────────────────────────────────────────
# The feed builder, track gates, GC and shared helpers moved to their own
# modules (services.aircraft_feed / track_gates / feed_gc / feed_helpers).
# These bindings keep every existing import site working; the mutable objects
# (e.g. _single_node_arc_cache) are only
# ever mutated in place by their owners, so shared bindings stay in sync.
from services.aircraft_feed import (  # noqa: E402,F401
    build_combined_aircraft_json,
    multinode_to_aircraft,
)
from services.feed_helpers import (  # noqa: E402,F401
    _estimate_velocity_from_motion,
    _estimate_velocity_ms_from_motion,
    _looks_like_same_aircraft,
    _record_arc_motion,
    adsb_capture_ts_ms,
    adsb_store,
    append_track_history,
    dedup_aircraft,
    position_distance_km,
    resolve_ground_truth_hex,
)
from services.track_gates import (  # noqa: E402,F401
    _bearing_deg,
    _build_single_node_arc,
    _cached_single_node_arc,
    _enu_to_lla,
    _record_accuracy_sample,
    _single_node_arc_cache,
    fresh_adsb,
    track_entry,
)
