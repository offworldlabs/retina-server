"""Put a v1 node into the pipeline the way every other source does.

A node reaches the map by landing in connected_nodes, going through
services/node_registration, and having its frames pushed onto one queue. This
does those three, so nothing downstream needs to know where the node came from.
"""

import hashlib
import json
import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import NODE_OFFLINE_THRESHOLD_S
from core import state
from core.nodes import Node, NodeConfig
from services import node_registration, node_sites
from services.node_config import canonical_config

if TYPE_CHECKING:
    from routes.node_schemas import DetectionFrame

logger = logging.getLogger(__name__)

# The pipeline expects three fields the v1 wire config does not carry. The same
# triple is in pipeline/passive_radar.py's DEFAULT_NODE_CONFIG and again as
# frame_processor's cfg.get fallbacks; all three have to move together.
_PIPELINE_DEFAULTS = {"doppler_min": -300, "doppler_max": 300, "min_doppler": 15}

# beam_azimuth_deg is passed through rather than defaulted: null is broadside
# and 0.0 is aimed due north, so substituting a value here would silently
# re-aim every node whose operator left it unset. resolve_beam_azimuth_deg in
# retina-analytics resolves the null.
_WIRE_FIELDS = (
    "rx_lat",
    "rx_lon",
    "rx_alt_ft",
    "tx_lat",
    "tx_lon",
    "tx_alt_ft",
    "fc_hz",
    "fs_hz",
    "beam_width_deg",
    "beam_azimuth_deg",
    "max_range_km",
)


async def _pipeline_config(session: AsyncSession, node_id: str) -> dict:
    row = (
        (
            await session.execute(
                select(NodeConfig).where(NodeConfig.node_id == node_id, NodeConfig.superseded_at.is_(None))
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        raise ValueError(f"{node_id} has no active configuration")
    config = {field: getattr(row, field) for field in _WIRE_FIELDS}
    config.update(_PIPELINE_DEFAULTS)
    return config


def pipeline_frame(frame: "DetectionFrame") -> dict:
    """The wire frame in the shape the frame queue's readers expect.

    `timestamp` is milliseconds, and `delay` needs no conversion: it is
    microseconds on the wire and microseconds on the queue.

    `adsb_hex` travels under its own key rather than `adsb`, which
    frame_processor reads as position reports. The contract's hex array is an
    association and carries no lat/lon, so filing it there would be filing an
    empty position for every detection.  It is always a full-length list here,
    whichever column the node sent the hexes in, or neither.

    The contract's `adsb` tags DO carry a position, so those are filed under
    `adsb` in the shape the TCP ingest has always produced (`alt_baro`, not
    `alt`, though it holds the geometric altitude wherever the node had one;
    see AdsbTag): frame_processor stores each one in the aircraft cache, the known
    lane claims against them (path 1), and the tracker reads them per
    detection.  Keys the node left null are omitted rather than sent as None —
    the geolocator branches on `"gs" in adsb`, and a None there would be read
    as a value.  Absent on the wire means absent here, so a hex-only node's
    frame is byte-identical to what it was.

    `seq` and `boot_id` are carried rather than dropped at the boundary: they are
    the pair the server counts loss against, and only meaningful together, since
    `seq` restarts from zero with the process.

    `tracker` and `tracks` travel under their own keys, for services.node_tracks,
    and only when the node sent them, so an untracked frame is byte-identical to
    what it was.  A track's `hit` indexes the arrays above as the node sent
    them.
    """
    out = {
        "timestamp": int(frame.t * 1000),
        "delay": list(frame.delay),
        "doppler": list(frame.doppler),
        "snr": list(frame.snr),
        "adsb_hex": _hexes(frame),
        "seq": frame.seq,
        "boot_id": frame.boot_id,
        "config_version": frame.config_version,
    }
    if frame.adsb is not None:
        out["adsb"] = [_tag_record(tag) if tag is not None else None for tag in frame.adsb]
    if frame.tracker is not None:
        out["tracker"] = {"run": frame.tracker.run}
        if frame.tracks is not None:
            out["tracks"] = [track.model_dump() for track in frame.tracks]
    return out


def _hexes(frame: "DetectionFrame") -> list[str | None]:
    """The frame's association as one hex or None per detection."""
    if frame.adsb_hex is not None:
        return list(frame.adsb_hex)
    if frame.adsb is not None:
        return [tag.hex if tag is not None else None for tag in frame.adsb]
    return [None] * len(frame.delay)


def _tag_record(tag) -> dict:
    """One wire AdsbTag as the per-detection record the pipeline reads."""
    rec = {"hex": tag.hex, "lat": tag.lat, "lon": tag.lon}
    optional = (
        ("alt_baro", tag.alt),
        ("gs", tag.gs),
        ("track", tag.track),
        ("expected_delay", tag.expected_delay),
        ("expected_doppler", tag.expected_doppler),
        ("delay_residual", tag.delay_residual),
        ("doppler_residual", tag.doppler_residual),
    )
    for key, value in optional:
        if value is not None:
            rec[key] = value
    return rec


def config_hash(config: dict) -> str:
    """The registry's config fingerprint. Shared so the ingest paths agree."""
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]


async def register_with_pipeline(session: AsyncSession, node: Node) -> None:
    config = await _pipeline_config(session, node.node_id)
    # Hashed before canonicalisation, and it must stay that way: the TCP
    # heartbeat compares a node's own hash against this one, and hashing the
    # canonical form would report config drift across the whole fleet on the
    # deploy that introduced it.
    declared_hash = config_hash(config)
    config = canonical_config(config)
    # Judged as the offline sweep judges it, rather than left to its next pass,
    # so a node that died before a deploy reads offline from the first node list
    # published after it. One never heard from is offline with no heartbeat,
    # which the sweep leaves alone and its first beat undoes.
    heard = node.last_seen_at
    online = heard is not None and datetime.now(UTC) - heard <= timedelta(seconds=NODE_OFFLINE_THRESHOLD_S)
    with state.connected_nodes_lock:
        state.connected_nodes[node.node_id] = {
            "config_hash": declared_hash,
            "config": config,
            "status": "active" if online else "disconnected",
            "last_heartbeat": heard.isoformat() if heard is not None else "",
            "peer": "v1",
            "is_synthetic": False,
            "capabilities": {"adsb_report": True},
        }
    # The entry above is where the node is published from, and how it is
    # published depends on where it stands: the two change together.
    node_sites.invalidate()
    # A live node's pipeline (if it has one yet) was built from whichever
    # config was active when it was first created; nothing else refreshes it,
    # so a config replacement must evict it here or the antenna geometry the
    # map and solver use lags until the node disconnects for 2 h. See
    # evict_pipeline's docstring — a no-op for a fresh registration.
    node_registration.evict_pipeline(node.node_id)
    await node_registration.register_node(node.node_id, config)
    logger.info("node_api: registered %s with the pipeline", node.node_id)


async def reregister_changed(session: AsyncSession, node_ids: Iterable[str]) -> list[str]:
    """Register again each of `node_ids` whose active configuration the pipeline does not hold. Returns those ids.

    For a registry write that did not come through this process's own routes,
    which is the registry mirror's receiver (services/registry_mirror.py).
    Registration and PUT /config call register_with_pipeline themselves; a row
    written straight to the database tells nobody, and the pipeline keeps the
    geometry it was primed with until the next restart. A receiver moved to a
    new site and tower was solved against the old ones for as long as the
    process ran.

    Decided by the config hash, so naming a node whose configuration has not
    moved costs two reads and evicts nothing. The mirror relies on that: it
    names every node production has heard from, every minute.

    Only an entry the registry itself made (peer "v1") is touched. A node that
    reached this process another way declared its configuration over that
    connection, and the bulk endpoint keeps the entries it made in step with
    their sender (routes/radar.py). A node the pipeline does not hold is left
    out too: its first frame registers it, and bringing back one an
    administrator retired here (services/node_retirement.py) is a restart's
    business, not a push's.

    Active nodes only, as prime_pipeline: one retired or blocked since is left
    where it is, retirement being an explicit operation. A node with no active
    configuration is skipped. One whose registration fails is logged and its
    entry put back as it stood, so the next call that names it tries again.
    """
    ids = sorted(set(node_ids))
    if not ids:
        return []
    nodes = (await session.execute(select(Node).where(Node.node_id.in_(ids), Node.status == "active"))).scalars().all()
    changed: list[str] = []
    for node in nodes:
        try:
            declared = config_hash(await _pipeline_config(session, node.node_id))
        except ValueError:
            continue
        with state.connected_nodes_lock:
            known = state.connected_nodes.get(node.node_id)
            stale = known is not None and known.get("peer") == "v1" and known.get("config_hash") != declared
        if not stale:
            continue
        try:
            await register_with_pipeline(session, node)
        except Exception:
            # register_with_pipeline writes the entry before it registers, so a
            # failure after that would leave the new hash standing over stores
            # that never took the new geometry, and no later call would see
            # anything to do. The entry goes back as it stood.
            with state.connected_nodes_lock:
                state.connected_nodes[node.node_id] = known
            node_sites.invalidate()
            logger.exception("node_api: %s could not be registered again after its configuration changed", node.node_id)
            continue
        changed.append(node.node_id)
    return changed


def mark_heard(node_id: str, at: datetime) -> None:
    """Stamp a registered node as heard from at `at`, and so online again.

    The offline sweep (routes.admin.check_node_health) marks a silent node
    disconnected and leaves it registered, so hearing from it is what undoes
    that. A node that is not registered is left alone.
    """
    with state.connected_nodes_lock:
        entry = state.connected_nodes.get(node_id)
        if entry is not None:
            entry["last_heartbeat"] = at.isoformat()
            entry["status"] = "active"


async def prime_pipeline(session: AsyncSession) -> int:
    """Load every active node into the in-process registries. Returns how many.

    connected_nodes, node_analytics and node_associator all start empty in a fresh
    process, and only registration and PUT /config write to them. Without this, a
    deploy makes every node disappear from the pipeline, the heartbeat handler
    raises KeyError on connected_nodes, and nothing recovers: the node client is
    spec-compliant and will not re-register to fix it.
    """
    nodes = (await session.execute(select(Node).where(Node.status == "active"))).scalars().all()
    primed = 0
    for node in nodes:
        try:
            await register_with_pipeline(session, node)
        except ValueError:
            logger.warning("node_api: %s has no active configuration, not primed", node.node_id)
            continue
        primed += 1
    # WARNING rather than INFO deliberately. Under uvicorn the root logger sits
    # at WARNING, so an INFO line here is invisible in every deployed
    # environment, and this is the one line that says whether the fleet came
    # back after a deploy. Same trap that hid n2_unconfirmed (core/state.py).
    logger.warning("node_api: primed %d node(s) into the pipeline", primed)
    return primed


async def prime_pipeline_at_startup() -> int:
    """Prime from the application's own session, and never take startup down.

    Imported inside the function so the session maker is resolved at call time:
    module import order in main.py would otherwise bind it before tests can
    substitute one.

    A failure here costs the v1 fleet its pipeline membership until the next
    restart, which is bad but recoverable. Raising instead would abort the
    lifespan and take the whole API down with it.
    """
    import core.users
    from services.alerting import send_alert

    # Only the server runs this, so only the server writes the file.
    node_sites.keep_on_disk()
    try:
        async with core.users.async_session_maker() as session:
            return await prime_pipeline(session)
    except Exception as exc:
        logger.exception("node_api: priming the pipeline failed, no v1 node is registered")
        send_alert("node_priming_failed", "Node pipeline priming failed at startup", {"error": str(exc)})
        return 0


def submit_frame(node_id: str, frame: dict) -> bool:
    """Push one frame. False means the queue was full and the frame was dropped."""
    frame["_node_id"] = node_id
    try:
        state.frame_queue.put_nowait((node_id, frame))
    except Exception:
        state.bump_counter("frames_dropped")
        return False
    return True
