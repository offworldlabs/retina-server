"""Node analytics and inter-node association endpoints.

The reads take an API key or an entitled session (core/data_access.py). Only
internal access, an administrator or the radar key, is shown the synthetic
fleet; every other caller gets the real nodes alone, by the one test of a real
node (routes/output.real_node_ids), with a ref resolved to its node first.
"""

import os
import time
from collections import Counter

import orjson
from fastapi import APIRouter, Body, Depends, Header, HTTPException
from fastapi.responses import Response
from retina_analytics.trust import AdsReportEntry

from core import state
from core.data_access import Principal, require_data_access
from core.radar_key import radar_key_admits
from routes.output import once_per_source, real_node_ids
from services import anomaly_events, node_bias, performance_views
from services.node_refs import id_for_identity, public_analytics, public_identity, published_identity
from services.public_location import public_node_summary
from services.publication import is_private, private_node_ids
from services.tasks.analytics_refresh import _percentile, without_synthetic_nodes

_RADAR_API_KEY = os.getenv("RADAR_API_KEY", "")

router = APIRouter(tags=["analytics"])


@router.get("/api/radar/analytics")
async def radar_analytics(real_only: bool = False, principal: Principal = Depends(require_data_access)):
    """The published per-node analytics map: the cached bytes as they are.

    The real-only variant for a key or a session, whatever `real_only` says;
    internal access chooses. A node registered private is in neither for
    anybody, its owner included: the owner reads it, unfuzzed, from GET
    /api/auth/me/analytics (routes/owner.py). Either way the route is one
    cached-bytes write, the same object rather than a re-serialisation, so
    there is nothing here for a cache to file under the wrong caller.
    """
    # Read for its failure alone: until a policy has been read this answers the
    # retryable 503 the other policy-dependent reads do (main.py), and once one
    # has, the cached bytes were built under it.
    private_node_ids()
    real_only = real_only or not principal.internal
    cached = state.latest_analytics_real_bytes if real_only else state.latest_analytics_bytes
    return Response(content=cached, media_type="application/json")


@router.get("/api/radar/analytics/{node_ref}")
async def radar_node_analytics(node_ref: str, principal: Principal = Depends(require_data_access)):
    # Addressed in published identities: the path parameter is the handle the
    # listing publishes, never the private id behind it.
    #
    # Every miss is the same 404 with the same detail, and the detail does not
    # quote what was asked for: an unknown ref, a node with no analytics and a
    # node whose owner registered it private must be indistinguishable, or the
    # answer confirms the existence this route is meant not to.  Same status
    # the cached listing produces by omission, so the two surfaces agree.
    #
    # The node's owner gets that 404 too, as the listing above leaves the node
    # out for them: GET /api/auth/me/nodes/{node_id}/analytics is theirs.
    #
    # A synthetic node is the same 404 for anyone but internal access, as the
    # real-only listing leaves it out.
    node_id = id_for_identity(node_ref)
    if node_id is None or is_private(node_id) or (not principal.internal and node_id not in real_node_ids()):
        raise HTTPException(status_code=404, detail="Node not found")
    summary = state.node_analytics.get_node_summary(node_id)
    if summary.keys() == {"node_id"}:
        raise HTTPException(status_code=404, detail="Node not found")
    # Same blocks as the cached /api/radar/analytics payload, built fresh — so
    # the same receiver-geometry rewrite has to happen here too, or this route
    # is the hole the cached one closed.  See services/public_location.py.
    # Keyed on the node_id, which is what the fuzz offset is HMAC-keyed on.
    summary = public_node_summary(node_id, summary)
    # Backend-computed bias estimate from claim residuals — same conditional
    # shape as the manager's own blocks: present only once the node has
    # residual history.  The trust block above already blends backend-fed
    # samples (see its samples_by_provenance breakdown).
    bias = node_bias.node_summary(node_id)
    if bias is not None:
        summary = {**summary, "node_bias": bias}
    # The identity scrub the cached listing runs, on one node's entry: naming
    # the node by its ref while leaving raw ids in the value would publish the
    # mapping between the two.  The fleet is the vocabulary, because a summary
    # can name other nodes (a reputation penalty quotes the neighbour it
    # disagreed with); it is the same 60 s-cached map the refresh task reads.
    # A real node's summary can quote a synthetic neighbour, which nobody but
    # internal access is shown, as the real-only listing does not show it.
    fleet = state.node_analytics.get_all_summaries()
    published = public_analytics({node_id: summary}, {}, fleet)
    if not principal.internal:
        with state.connected_nodes_lock:
            connected = dict(state.connected_nodes)
        published = without_synthetic_nodes(published, fleet, connected)
    published = published["nodes"]
    if node_ref not in published:
        raise HTTPException(status_code=404, detail="Node not found")
    # After the scrub, which never sees it: the block is an allow-list of the node's
    # file, with no id or bearing to take out.
    return {**published[node_ref], "node_ref": node_ref, "performance": performance_views.keyed(node_id)}


@router.post("/api/radar/analytics/adsb-report")
async def submit_adsb_report(
    body: dict = Body(...),
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    if not radar_key_admits(_RADAR_API_KEY, x_api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")
    required = ["node_id", "predicted_delay", "measured_delay"]
    missing = [k for k in required if k not in body]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing: {missing}")

    entry = AdsReportEntry(
        # Server-stamped when the node omits it: the field is optional by
        # contract, and cross-validation gates on the sample's age, so a
        # default of 0 would exclude that node's reports from the check
        # entirely rather than merely dating them coarsely.
        timestamp_ms=body.get("timestamp_ms") or int(time.time() * 1000),
        predicted_delay=body["predicted_delay"],
        predicted_doppler=body.get("predicted_doppler", 0),
        measured_delay=body["measured_delay"],
        measured_doppler=body.get("measured_doppler", 0),
        adsb_hex=body.get("adsb_hex", ""),
        adsb_lat=body.get("adsb_lat", 0),
        adsb_lon=body.get("adsb_lon", 0),
    )
    state.node_analytics.record_adsb_correlation(body["node_id"], entry)
    ts = state.node_analytics.trust_scores.get(body["node_id"])
    return {
        "status": "recorded",
        "trust_score": round(ts.score, 4) if ts else 0.0,
        "n_samples": len(ts.samples) if ts else 0,
    }


@router.get("/api/radar/association/overlaps")
async def association_overlaps(principal: Principal = Depends(require_data_access)):
    """Which node pairs have an overlapping detection zone, and how big it is.

    Serves no geometry, so nothing here is fuzzed and it stays public.  The
    overlap zones are computed FROM node positions, but
    ``NodeAssociator.get_overlap_summary()`` emits only the two node ids, a
    grid-point count, the delay/Doppler gates and a has_overlap flag — no
    coordinates, no grid, no extent.  Both ids are published as node_refs, as
    is every entry of ``registered_nodes``; the same is true of the copy
    ``/api/radar/association/status`` serves, which must stay in ref space or
    the two payloads join on a shared pair to give the mapping away.  A node
    registered private is in neither: no zone that names it, no entry in
    ``registered_nodes`` (services/tasks/analytics_refresh.py).
    A pair count and a gate width constrain the inter-node distance far too
    loosely to locate either node, so admin-gating this would cost the map its
    coverage layer and buy nothing.  If this payload ever grows a lat/lon (a
    zone centroid, a bounding box, the grid itself), it has to be rebuilt from
    published positions or moved behind require_admin before it ships.

    A key or a session is shown the real nodes alone: no zone naming another
    node, and no other node among ``registered_nodes``.
    """
    cached = state.latest_overlaps_bytes
    return Response(content=cached if principal.internal else _real_overlaps(cached), media_type="application/json")


@once_per_source
def _real_overlaps(source: bytes) -> bytes:
    # The payload names nodes by ref, and only the node behind a ref says
    # whether it is real; a synthetic node publishes under its own id.
    real = real_node_ids()

    def is_real(ref: str) -> bool:
        return id_for_identity(ref) in real

    overlaps = orjson.loads(source)
    return orjson.dumps(
        {
            "overlaps": [z for z in overlaps.get("overlaps", []) if is_real(z["node_a"]) and is_real(z["node_b"])],
            "registered_nodes": [ref for ref in overlaps.get("registered_nodes", []) if is_real(ref)],
        }
    )


@router.get("/api/radar/accuracy")
async def radar_accuracy(principal: Principal = Depends(require_data_access)):
    """Solver-vs-ADS-B accuracy stats (mean, median, P95, per-source breakdown)."""
    if principal.internal:
        return Response(content=state.latest_accuracy_bytes, media_type="application/json")
    return Response(content=orjson.dumps(_real_accuracy()), media_type="application/json")


def _real_accuracy() -> dict:
    """The accuracy stats over the samples of real traffic alone.

    The shape and rounding of the cached stats (services/tasks/analytics_refresh
    _refresh_accuracy_stats), built at the call, since the samples carry no
    node. A sample is the simulation's when its aircraft is one the simulation
    drives, or when it is a dark solve, whose error is measured against
    simulation truth (services/tasks/solve_history.py). Velocity is measured
    against simulation truth alone, so it is left empty.
    """
    simulated = set(state.ground_truth_trails) | set(state.ground_truth_meta)
    samples = [s for s in list(state.accuracy_samples) if s.get("hex") not in simulated and s.get("lane") != "dark"]
    if not samples:
        return {"n_samples": 0}

    by_source: dict[str, list[float]] = {}
    for sample in samples:
        by_source.setdefault(sample["position_source"], []).append(sample["error_km"])
    return {
        **_error_stats(sorted(s["error_km"] for s in samples)),
        "by_source": {source: _error_stats(sorted(errors)) for source, errors in by_source.items()},
        "velocity": {},
    }


def _error_stats(errors: list[float]) -> dict:
    """n, mean, median, P95 and max of sorted errors, rounded as the cached stats round them."""
    n = len(errors)
    return {
        "n_samples": n,
        "mean_km": round(sum(errors) / n, 4),
        "median_km": round(_percentile(errors, 50), 4),
        "p95_km": round(_percentile(errors, 95), 4),
        "max_km": round(errors[-1], 4),
    }


@router.get("/api/radar/association/status")
async def association_status(principal: Principal = Depends(require_data_access)):
    """What association is currently doing.

    This used to report ``pending_frames``, ``pending_frame_age_ms`` and a
    ``frame_skew`` block.  All three read state that only ``submit_frame``
    writes, and the server has run ``submit_tracks`` since the track path took
    over — so all three had been reporting empty or zero, indefinitely, while
    looking like live telemetry.  They are replaced by the counters that do
    move on the path in use.

    Unauthenticated, and its sibling ``/api/radar/association/overlaps``
    publishes the same pair list under refs, so every identifier here is a ref
    too: one payload naming a pair by id beside another naming it by ref is a
    join on a shared key, and the mapping comes out of it.

    A node registered private is left out as it is from the overlaps payload:
    no pending_tracks entry, no zone naming it, and not in the two counts,
    which would otherwise say how many there are. For a key or a session so
    is every node that is not real; the counters are process-wide and stay.
    """
    _a = state.node_associator
    _private = private_node_ids()
    _real = None if principal.internal else real_node_ids()

    def _shown(nid: str) -> bool:
        return nid not in _private and (_real is None or nid in _real)

    _pending = {
        ref: len(tracks)
        for nid, tracks in list(_a._pending_tracks.items())
        if _shown(nid) and (ref := published_identity(nid, _private)) is not None
    }
    _zones = [z for z in _a.get_overlap_summary() if _shown(z["node_a"]) and _shown(z["node_b"])]
    # A zone names both of its nodes, so it survives only if both resolve, the
    # same rule the overlaps payload applies.
    _overlaps = []
    for _z in _zones:
        _ra, _rb = public_identity(_z["node_a"]), public_identity(_z["node_b"])
        if _ra is None or _rb is None:
            continue
        _overlaps.append({**_z, "node_a": _ra, "node_b": _rb})
    return {
        "registered_nodes": sum(1 for nid in list(_a.node_geometries) if _shown(nid)),
        "overlap_zones": len(_zones),
        # Node pairs that got no grid because the two nodes are in different
        # worlds (node_world above).  Read next to overlap_zones: on a fleet
        # of 50 synthetic nodes over the same city as 8 receivers it is the
        # 400 sim/real pairs whose grids could only ever have paired a
        # simulated echo with a real one.  Counted per pair considered, so it
        # keeps rising as nodes re-register — zero means the fleet is single-
        # world (or untagged), not that the gate is off.
        "assoc_world_skipped_pairs": getattr(_a, "assoc_world_skipped_pairs", 0),
        # Confirmed single-node tracks each node last submitted; these are what
        # pairings are drawn from.
        "pending_tracks": _pending,
        # Track-pairing outcomes since boot.  gated is everything past the
        # coarse delay grid; unfitted counts the pairings handed to the solver
        # worker (which runs the fit and the n=2 gate); deferred counts rounds
        # a budget cut short; superseded counts pairings dropped because a
        # better-ranked one claiming the same track implied a velocity theirs
        # contradicts; cluster_splits counts position clusters that held two
        # tracks of one node and were emitted as one solver input each.  All
        # five are the live production surface.
        "track_pairs": {
            "gated": getattr(_a, "track_pairs_gated", 0),
            "unfitted": getattr(_a, "track_pairs_unfitted", 0),
            "deferred": getattr(_a, "track_pairs_deferred", 0),
            "superseded": getattr(_a, "track_pairs_superseded", 0),
            "cluster_splits": getattr(_a, "cluster_splits", 0),
        },
        # Inline-fit counters — permanently zero in production BY DESIGN
        # (state.py builds the associator with cv_fit=None; only the offline
        # bench's inline mode exercises the chi2 threshold).  Split out so
        # nobody reads a structural zero as "no rejections happening".
        # superseded used to live here too, and no longer can: the deferred
        # path now has an exclusivity stage of its own, so the counter moves
        # in production.
        "track_pairs_inline_only": {
            "accepted": getattr(_a, "track_pairs_accepted", 0),
            "rejected": getattr(_a, "track_pairs_rejected", 0),
        },
        # Top-down claiming (ASSOC_CLAIM_MODE) since boot.  rounds/matched/
        # conflicts/anchored_inputs are all live in shadow too — _claim_round
        # computes and counts them unconditionally; shadow only forces the
        # RETURNED anchored-input list (and claimed ids) back to empty
        # afterward, in submit_tracks_round, which is what makes it provably
        # inert downstream.  tracklets_excluded is the one that only ever
        # moves in active mode, since the exclusion filter never runs
        # against an empty claimed-ids map.  off mode reads zero everywhere
        # here BY DESIGN, not because nothing is happening.
        "claiming": {
            "mode": _a.claim_mode,
            "rounds": getattr(_a, "claim_rounds", 0),
            "matched": getattr(_a, "claims_matched", 0),
            "conflicts": getattr(_a, "claim_conflicts", 0),
            "anchored_inputs": getattr(_a, "anchored_inputs_emitted", 0),
            "tracklets_excluded": getattr(_a, "tracklets_excluded", 0),
        },
        # ADS-B seeding (ADSB_SEED_MODE), same "cumulative since boot,
        # shadow moves everything but tracklets_excluded" shape as claiming
        # above: tagged/no_state/gate_rejects/inputs_emitted move in shadow
        # too — _adsb_seed_round computes and counts them unconditionally;
        # tracklets_excluded only moves in active, since the exclusion
        # filter never runs against an empty tagged-ids map.  off reads
        # zero everywhere here BY DESIGN.
        "adsb_seed": {
            "mode": _a.adsb_seed_mode,
            "rounds": getattr(_a, "adsb_seed_rounds", 0),
            "tagged": getattr(_a, "adsb_tracklets_tagged", 0),
            "no_state": getattr(_a, "adsb_seed_no_state", 0),
            "gate_rejects": getattr(_a, "adsb_seed_gate_rejects", 0),
            "world_rejects": getattr(_a, "adsb_seed_world_rejects", 0),
            "tracklets_excluded": getattr(_a, "adsb_tracklets_excluded", 0),
            "inputs_emitted": getattr(_a, "adsb_inputs_emitted", 0),
        },
        "overlaps": _overlaps,
    }


@router.get("/api/radar/anomalies")
async def radar_anomalies(principal: Principal = Depends(require_data_access)):
    """Anomaly metrics: summary, breakdown by type, timeline, geographic clusters, recent events."""
    now = time.time()

    if principal.internal:
        with state.anomaly_lock:
            log_snapshot = list(state.anomaly_log)
            active_hexes = set(state.anomaly_hexes)
        # --- Live anomaly types from aircraft.json ---
        # The redacted feed: this route is served beyond the owners, and an
        # anomaly count is still a statement about a private node's detections.
        live_aircraft = state.latest_aircraft_json_public.get("aircraft", [])
    else:
        # The flagged hexes and the full feed mix both fleets, so a key or a
        # session is answered from the real-only feed's flagged aircraft, and
        # from the log's real events: those were logged from that same
        # redacted feed (services/anomaly_events.py), the simulation's never.
        with state.anomaly_lock:
            log_snapshot = [ev for ev in state.anomaly_log if anomaly_events.fleet_of(ev) == "real"]
        live_aircraft = _real_anomalous(state.latest_real_aircraft_json_bytes)
        active_hexes = {ac["hex"] for ac in live_aircraft if ac.get("hex")}
    live_type_counts: Counter = Counter()
    for ac in live_aircraft:
        if ac.get("is_anomalous"):
            for atype in ac.get("anomaly_types", []):
                live_type_counts[atype] += 1

    # --- Breakdown by type from log + live ---
    log_type_counts: Counter = Counter()
    for ev in log_snapshot:
        log_type_counts[ev.get("reason", "unknown")] += 1

    by_type = dict(log_type_counts + live_type_counts)

    # --- Unique hexes in log ---
    unique_hexes = {ev.get("hex") for ev in log_snapshot if ev.get("hex")}

    # --- Timeline: 1-hour buckets over last 24h ---
    bucket_size = 3600
    cutoff = now - 86400
    buckets: Counter = Counter()
    for ev in log_snapshot:
        ts = ev.get("ts", 0)
        if ts >= cutoff:
            b = int(ts // bucket_size) * bucket_size
            buckets[b] += 1

    # Fill empty buckets so the chart is continuous
    timeline = []
    if buckets:
        first = min(buckets)
        last = max(buckets)
    else:
        first = int(cutoff // bucket_size) * bucket_size
        last = int(now // bucket_size) * bucket_size
    b = first
    while b <= last:
        timeline.append({"ts": b, "count": buckets.get(b, 0)})
        b += bucket_size

    # --- Geographic clusters: 0.1° grid ---
    geo_grid: dict[tuple, list] = {}
    for ev in log_snapshot:
        lat = ev.get("lat")
        lon = ev.get("lon")
        if lat is None or lon is None:
            continue
        key = (round(lat, 1), round(lon, 1))
        geo_grid.setdefault(key, []).append(ev.get("reason", "unknown"))

    clusters = []
    for (glat, glon), reasons in geo_grid.items():
        dominant = Counter(reasons).most_common(1)[0][0] if reasons else "unknown"
        clusters.append(
            {
                "lat": glat,
                "lon": glon,
                "count": len(reasons),
                "dominant_type": dominant,
            }
        )
    clusters.sort(key=lambda c: c["count"], reverse=True)

    # --- Most common anomaly type ---
    all_types = log_type_counts + live_type_counts
    most_common = all_types.most_common(1)[0][0] if all_types else None

    payload = {
        "summary": {
            "active_count": len(active_hexes),
            "total_events": len(log_snapshot),
            "unique_hexes": len(unique_hexes),
            "most_common_type": most_common,
        },
        "by_type": by_type,
        "timeline": timeline,
        "geographic_clusters": clusters[:50],
        "recent_events": log_snapshot,
    }
    return Response(
        content=orjson.dumps(payload, option=orjson.OPT_SERIALIZE_NUMPY),
        media_type="application/json",
    )


@once_per_source
def _real_anomalous(source: bytes) -> list[dict]:
    """The real-only feed's aircraft flagged anomalous."""
    return [ac for ac in orjson.loads(source).get("aircraft", []) if ac.get("is_anomalous")]
