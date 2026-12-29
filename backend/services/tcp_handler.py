"""TCP server handler implementing the RETINA node protocol.

Handles: HELLO → CONFIG → HEARTBEAT → DETECTION → chain-of-custody messages.
"""

import asyncio
import hmac
import json
import logging
import os
import time
from datetime import datetime, timezone

from pydantic import ValidationError

from config.constants import IQ_COMMITMENTS_MAX_PER_NODE
from core import state
from core.node_ids import DESKTOP, system_of
from services import node_registration
from services.custody import MalformedEntry, RegisterNodeRequest, ingest_chain_entry
from services.feed_helpers import adsb_capture_ts_ms, adsb_store
from services.geo import valid_latlon
from services.id_utils import normalize_hex_key
from services.node_config import canonical_config

# The synthetic-id test lives in services/node_kind.py, which the tracks archive
# can import without this module's app state. Both names stay importable from
# here (explicit self-alias, so the re-export is not read as an unused import).
from services.node_kind import SYNTHETIC_NODE_PREFIXES as SYNTHETIC_NODE_PREFIXES
from services.node_kind import is_synthetic_node

# Optional shared token for node authentication. If not set, any node can connect.
_RADAR_NODE_TOKEN: str | None = os.getenv("RADAR_NODE_TOKEN")
_RETINA_ENV = os.getenv("RETINA_ENV", "").lower()
if not _RADAR_NODE_TOKEN:
    if _RETINA_ENV not in ("dev", "test"):
        logging.warning(
            "RADAR_NODE_TOKEN is not set — any TCP client can register as a radar node. "
            "Set it in backend/.env to require node authentication."
        )

# TCP connection limits
_MAX_TCP_CONNECTIONS = int(os.getenv("MAX_TCP_CONNECTIONS", "500"))
_MAX_BUF_SIZE = 1_048_576  # 1 MB max buffer before newline — prevents memory exhaustion
_active_tcp_connections = 0
_tcp_connections_lock = asyncio.Lock()


# Lazy import to avoid circular dependency — routes.admin must be importable first
def _log_event(category: str, message: str, severity: str = "info", meta: dict | None = None):
    try:
        from routes.admin import log_event

        log_event(category, message, severity, meta)
    except Exception:
        logging.debug("event log write failed", exc_info=True)


RETINA_PROTOCOL_VERSION = "1.0"
SERVER_CAPABILITIES = {
    "config_request": True,
    "adsb_report": True,
    "association": True,
    "analytics": True,
    "coverage_map": True,
}


def _validate_node_config(config: dict) -> str | None:
    """Return an error message if the node config is invalid, else None."""
    # rx_lat/rx_lon present and explicitly null is a positionless
    # registration, not a missing one: dict.get's single-default form cannot
    # tell that apart from the keys being absent, which still falls back to
    # the legacy flat lat/lon form.
    _explicit_positionless = (
        "rx_lat" in config and "rx_lon" in config and config["rx_lat"] is None and config["rx_lon"] is None
    )
    if not _explicit_positionless:
        # Accept both flat lat/lon and rx_lat/rx_lon forms
        lat = config.get("rx_lat", config.get("lat"))
        lon = config.get("rx_lon", config.get("lon"))
        if lat is None or lon is None:
            return "missing lat/lon (expected rx_lat/rx_lon or lat/lon)"
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return f"non-numeric lat/lon: {lat!r}, {lon!r}"
        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            return f"lat/lon out of range: {lat}, {lon}"
    bw = config.get("beam_width_deg")
    if bw is not None:
        try:
            bw = float(bw)
        except (TypeError, ValueError):
            return f"non-numeric beam_width_deg: {bw!r}"
        if not (0 < bw <= 360):
            return f"beam_width_deg out of range: {bw}"
    mr = config.get("max_range_km")
    if mr is not None:
        try:
            mr = float(mr)
        except (TypeError, ValueError):
            return f"non-numeric max_range_km: {mr!r}"
        if mr <= 0:
            return f"max_range_km must be positive: {mr}"
    return None


def _desktop_id_named(msg: dict) -> str | None:
    """The desktop's id a message names, if it names one. A desktop speaks only
    the v1 API, with its own token, so no TCP connection may use its id."""
    capture = msg.get("capture")
    for named in (msg.get("node_id"), capture.get("node_id") if isinstance(capture, dict) else None):
        if isinstance(named, str) and system_of(named) == DESKTOP:
            return named
    return None


async def _send_msg(writer: asyncio.StreamWriter, msg: dict):
    writer.write(json.dumps(msg).encode("utf-8") + b"\n")
    await writer.drain()


async def handle_tcp_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    """Handle a single TCP connection from a radar node.

    Implements the RETINA node protocol:
      1. Node sends HELLO → server validates version
      2. Node sends CONFIG → server stores config, replies CONFIG_ACK
      3. Steady state: node sends HEARTBEAT + DETECTION messages
      4. Server sends CONFIG_REQUEST if heartbeat config hash mismatches
    """
    global _active_tcp_connections
    peer = writer.get_extra_info("peername")

    # Enforce connection limit
    async with _tcp_connections_lock:
        if _active_tcp_connections >= _MAX_TCP_CONNECTIONS:
            logging.warning("Radar TCP: rejecting connection from %s — limit %d reached", peer, _MAX_TCP_CONNECTIONS)
            writer.close()
            return
        _active_tcp_connections += 1

    logging.info("Radar TCP: new connection from %s (active=%d)", peer, _active_tcp_connections)
    buf = b""
    node_id = None
    # Set only by a HELLO that passed the token check. CONFIG also sets
    # node_id, so REGISTER_KEY and CHAIN_ENTRY are checked against this one.
    hello_node_id = None

    try:
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                break
            buf += chunk
            # Guard against clients that never send a newline
            if len(buf) > _MAX_BUF_SIZE:
                logging.warning("Radar TCP: buffer overflow from %s (node=%s) — disconnecting", peer, node_id)
                break
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except (ValueError, RecursionError):
                    logging.debug("Radar TCP: malformed JSON from %s", peer)
                    continue
                if not isinstance(msg, dict):
                    logging.debug("Radar TCP: non-object message from %s", peer)
                    continue

                # Before node_id is taken from the message: the disconnect
                # below would otherwise mark the desktop itself as gone.
                desktop_id = _desktop_id_named(msg)
                if desktop_id:
                    logging.warning("Radar TCP: AUTH_FAIL from %s (%s) — a desktop's id", desktop_id, peer)
                    await _send_msg(writer, {"type": "AUTH_FAIL", "error": "desktop nodes use the v1 API"})
                    writer.close()
                    return

                msg_type = msg.get("type")

                # ── HELLO ──────────────────────────────────────────
                if msg_type == "HELLO":
                    node_id = msg.get("node_id", f"unknown-{peer}")
                    version = msg.get("version", "0.0")
                    is_synth = msg.get("is_synthetic", is_synthetic_node(node_id))
                    caps = msg.get("capabilities", {})

                    # Token authentication (if RADAR_NODE_TOKEN is set)
                    if _RADAR_NODE_TOKEN:
                        client_token = msg.get("token", "")
                        if not hmac.compare_digest(client_token, _RADAR_NODE_TOKEN):
                            logging.warning("Radar TCP: AUTH_FAIL from %s (%s) — bad token", node_id, peer)
                            await _send_msg(writer, {"type": "AUTH_FAIL", "error": "invalid token"})
                            writer.close()
                            return
                    hello_node_id = node_id

                    logging.info(
                        "Radar TCP: HELLO from %s (v%s, synthetic=%s, caps=%s)",
                        node_id,
                        version,
                        is_synth,
                        list(caps.keys()),
                    )
                    continue

                # ── CONFIG ─────────────────────────────────────────
                if msg_type == "CONFIG":
                    if node_id is None:
                        node_id = msg.get("node_id", f"unknown-{peer}")
                    config_hash = msg.get("config_hash", "")
                    config_payload = msg.get("config", {})
                    # Validate node config before accepting
                    cfg_err = _validate_node_config(config_payload)
                    if cfg_err:
                        logging.warning("Radar TCP: rejected CONFIG from %s: %s", node_id, cfg_err)
                        await _send_msg(writer, {"type": "CONFIG_NACK", "error": cfg_err})
                        continue
                    # config_hash stays the node's own, computed over what it
                    # sent: the heartbeat drift check compares against it.
                    canonical = canonical_config(config_payload)
                    is_synth = msg.get("is_synthetic", is_synthetic_node(node_id))
                    _was_disconnected = state.connected_nodes.get(node_id, {}).get("status") == "disconnected"
                    # Both sides canonical, or every reconnect would look like a
                    # config change and evict the node's pipeline.
                    _config_changed = state.connected_nodes.get(node_id, {}).get("config") != canonical
                    with state.connected_nodes_lock:
                        state.connected_nodes[node_id] = {
                            "config_hash": config_hash,
                            "config": canonical,
                            "status": "active",
                            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
                            "peer": str(peer),
                            "is_synthetic": is_synth,
                            "capabilities": msg.get("capabilities", {}),
                            "first_seen_ts": state.connected_nodes.get(node_id, {}).get("first_seen_ts", time.time()),
                        }
                        active_count = sum(
                            1 for n in state.connected_nodes.values() if n.get("status") != "disconnected"
                        )
                        state.peak_connected_nodes = max(state.peak_connected_nodes, active_count)
                    if _config_changed:
                        # This handshake also runs on every reconnect, most of
                        # which resend the same config — that must not reset
                        # the node's in-flight tracker state. Only a config
                        # that actually moved evicts the cached pipeline, or a
                        # corrected aim or beam width would never reach the
                        # map until the node went 2 h without reconnecting.
                        # See evict_pipeline's docstring — a no-op for a node
                        # with nothing cached yet.
                        node_registration.evict_pipeline(node_id)
                    logging.info("Radar TCP: CONFIG from %s (hash=%s, synthetic=%s)", node_id, config_hash, is_synth)
                    if _was_disconnected:
                        _log_event(
                            "node",
                            f"Node {node_id} reconnected (hash={config_hash[:8]}, synthetic={is_synth})",
                            "info",
                            {
                                "node_id": node_id,
                                "config_hash": config_hash,
                                "is_synthetic": is_synth,
                                "reconnect": True,
                            },
                        )
                    else:
                        _log_event(
                            "node",
                            f"Node {node_id} connected (hash={config_hash[:8]}, synthetic={is_synth})",
                            "info",
                            {"node_id": node_id, "config_hash": config_hash, "is_synthetic": is_synth},
                        )
                    await _send_msg(
                        writer,
                        {
                            "type": "CONFIG_ACK",
                            "config_hash": config_hash,
                            "server_version": RETINA_PROTOCOL_VERSION,
                            "server_capabilities": SERVER_CAPABILITIES,
                        },
                    )
                    await node_registration.register_node(node_id, canonical)
                    continue

                # ── REGISTER_KEY (chain of custody) ────────────────
                if msg_type == "REGISTER_KEY":
                    await _handle_register_key(msg, hello_node_id, writer)
                    continue

                # ── CHAIN_ENTRY ────────────────────────────────────
                if msg_type == "CHAIN_ENTRY":
                    await _handle_chain_entry(msg, hello_node_id, writer)
                    continue

                # ── IQ_COMMITMENT ──────────────────────────────────
                if msg_type == "IQ_COMMITMENT":
                    await _handle_iq_commitment(msg, node_id, writer)
                    continue

                # ── HEARTBEAT ──────────────────────────────────────
                if msg_type == "HEARTBEAT":
                    await _handle_heartbeat(msg, node_id, writer)
                    continue

                # ── DETECTION ──────────────────────────────────────
                if msg_type == "DETECTION":
                    _enqueue_detection(msg, node_id)
                    # Yield to the event loop after each detection so
                    # HTTP handlers and other coroutines can run.
                    await asyncio.sleep(0)
                    continue

                # ── Legacy bare detection frame ────────────────────
                if "timestamp" in msg and msg_type is None:
                    if node_id:
                        msg["_node_id"] = node_id
                    try:
                        state.frame_queue.put_nowait((node_id or "tcp-unknown", msg))
                    except asyncio.QueueFull:
                        pass
                    continue

    except (asyncio.IncompleteReadError, ConnectionResetError):
        pass
    finally:
        async with _tcp_connections_lock:
            _active_tcp_connections -= 1
        if node_id and node_id in state.connected_nodes:
            with state.connected_nodes_lock:
                state.connected_nodes[node_id]["status"] = "disconnected"
                # Retention windows must age from *this* moment, not from
                # first_seen_ts — prune_synthetic_nodes reads it.
                state.connected_nodes[node_id]["disconnected_ts"] = time.time()
            _log_event(
                "node",
                f"Node {node_id} disconnected",
                "warning",
                {"node_id": node_id},
            )
        logging.info("Radar TCP: connection closed from %s (node=%s)", peer, node_id)
        writer.close()


# ── Sub-handlers (keep handle_tcp_client readable) ────────────────────────────


async def _handle_register_key(msg: dict, node_id: str | None, writer):
    """Register the key of the connection's HELLO node, `node_id`.

    Without an accepted HELLO, or under any other node id, nothing is stored:
    the key decides which entries verify, so it must come from the node the
    connection authenticated as.
    """
    from retina_custody.models import NodeIdentity

    if node_id is None:
        await _reject_key(writer, node_id, "no HELLO on this connection")
        return
    # The HTTP route's model, so both transports store the same bounded
    # strings: one value that does not serialise would fail /api/custody/status
    # and every snapshot.
    try:
        body = RegisterNodeRequest.model_validate(
            {
                "node_id": msg.get("node_id", node_id),
                "public_key_pem": msg.get("public_key_pem", ""),
                "fingerprint": msg.get("fingerprint", ""),
                "serial_number": msg.get("serial_number", ""),
                "signing_mode": msg.get("signing_mode", "software"),
            }
        )
    except ValidationError:
        await _reject_key(writer, node_id, "invalid key registration")
        return
    if body.node_id != node_id:
        await _reject_key(writer, node_id, "node_id mismatch")
        return
    identity = NodeIdentity(
        node_id=body.node_id,
        public_key_pem=body.public_key_pem,
        public_key_fingerprint=body.fingerprint,
        serial_number=body.serial_number,
        signing_mode=body.signing_mode,
        registered_at=datetime.now(timezone.utc).isoformat(),
    )
    state.node_identities[body.node_id] = identity
    logging.info(
        "Chain of custody: registered key for %s (mode=%s, fp=%s)",
        body.node_id,
        body.signing_mode,
        body.fingerprint[:12],
    )
    await _send_msg(
        writer,
        {
            "type": "KEY_ACK",
            "node_id": body.node_id,
            "fingerprint": body.fingerprint,
            "status": "registered",
        },
    )


async def _reject_key(writer, node_id: str | None, reason: str) -> None:
    logging.warning("Chain of custody: rejected key registration on the connection of %s: %s", node_id, reason)
    await _send_msg(writer, {"type": "KEY_ACK", "status": "rejected", "node_id": None, "reason": reason})


async def _handle_chain_entry(msg: dict, node_id: str | None, writer):
    # The entry is checked against the connection's HELLO node; the message's
    # own top-level node_id is not trusted.
    if node_id is None:
        reason = "no HELLO on this connection"
    else:
        try:
            result = ingest_chain_entry(node_id, msg.get("entry"), msg.get("batch"))
        except MalformedEntry as exc:
            reason = f"malformed entry: {exc}"
        else:
            await _send_msg(writer, {"type": "CHAIN_ENTRY_ACK", **result})
            return
    logging.warning("Chain entry from %s rejected: %s", node_id, reason)
    await _send_msg(
        writer,
        {
            "type": "CHAIN_ENTRY_ACK",
            "status": "rejected",
            "node_id": node_id,
            "entry_hash": None,
            "verified": False,
            "reason": reason,
            "batch_verified": None,
        },
    )


async def _handle_iq_commitment(msg: dict, node_id: str | None, writer):
    iq_data = msg.get("capture", {})
    iq_node_id = iq_data.get("node_id", node_id)
    if not iq_node_id:
        return
    if iq_node_id not in state.iq_commitments:
        state.iq_commitments[iq_node_id] = []
    iq_data["_received_at"] = datetime.now(timezone.utc).isoformat()
    state.iq_commitments[iq_node_id].append(iq_data)
    if len(state.iq_commitments[iq_node_id]) > IQ_COMMITMENTS_MAX_PER_NODE:
        state.iq_commitments[iq_node_id] = state.iq_commitments[iq_node_id][-IQ_COMMITMENTS_MAX_PER_NODE:]
    logging.info(
        "IQ commitment from %s (capture=%s, hash=%s...)",
        iq_node_id,
        iq_data.get("capture_id"),
        iq_data.get("iq_hash", "")[:12],
    )
    await _send_msg(
        writer,
        {
            "type": "IQ_COMMITMENT_ACK",
            "node_id": iq_node_id,
            "capture_id": iq_data.get("capture_id", ""),
            "status": "committed",
        },
    )


async def _handle_heartbeat(msg: dict, node_id: str | None, writer):
    hb_node_id = msg.get("node_id", node_id)
    hb_hash = msg.get("config_hash", "")
    hb_status = msg.get("status", "active")
    if hb_node_id and hb_node_id in state.connected_nodes:
        with state.connected_nodes_lock:
            state.connected_nodes[hb_node_id]["last_heartbeat"] = (
                msg.get("timestamp") or datetime.now(timezone.utc).isoformat()
            )
            state.connected_nodes[hb_node_id]["status"] = hb_status
        state.node_analytics.record_heartbeat(hb_node_id)
        stored_hash = state.connected_nodes[hb_node_id].get("config_hash", "")
        if stored_hash and hb_hash != stored_hash:
            logging.warning("Radar TCP: config drift for %s (expected=%s got=%s)", hb_node_id, stored_hash, hb_hash)
            _log_event(
                "config",
                f"Config drift detected for {hb_node_id} (expected={stored_hash[:8]}, got={hb_hash[:8]})",
                "warning",
                {"node_id": hb_node_id, "expected_hash": stored_hash, "actual_hash": hb_hash},
            )
            await _send_msg(writer, {"type": "CONFIG_REQUEST", "node_id": hb_node_id})


import time as _time_mod

_last_drop_log: float = 0.0  # monotonic timestamp of last drop warning

# Per-node rate limiting: skip heavy queue processing if a frame was already
# enqueued from this node within the last NODE_FRAME_MIN_INTERVAL_S seconds.
# ADS-B positions are always extracted regardless (fast-path below).
import os as _os

_NODE_MIN_INTERVAL_S: float = float(_os.getenv("NODE_FRAME_MIN_INTERVAL_S", "1.0"))
_per_node_last_enqueue: dict[str, float] = {}


def _reset_for_tests() -> None:
    """Restore this module's private state to boot values.  Tests only."""
    global _last_drop_log
    _per_node_last_enqueue.clear()
    _last_drop_log = 0.0


def _enqueue_detection(msg: dict, node_id: str | None):
    global _last_drop_log
    frame = msg.get("data", msg)
    if "timestamp" not in frame and "timestamp_ms" in frame:
        frame["timestamp"] = frame["timestamp_ms"]
    if "timestamp" not in frame:
        return
    if node_id:
        frame["_node_id"] = node_id

    # ALWAYS extract ADS-B positions immediately, even before queuing.
    # This keeps state.adsb_aircraft fresh regardless of queue depth.
    if node_id:
        _apply_synthetic_adsb(msg, node_id)

    # Per-node rate limiting: only send to the heavy pipeline at most
    # once per _NODE_MIN_INTERVAL_S.  Position is already captured above.
    now_m = _time_mod.monotonic()
    if node_id:
        last = _per_node_last_enqueue.get(node_id, 0.0)
        if (now_m - last) < _NODE_MIN_INTERVAL_S:
            # Counted, not silent: this is the only place a node's detections
            # are discarded on purpose, and until now nothing said how many.
            # state.frames_dropped is the queue-saturation counter and reads
            # zero throughout, so "the tracker sees every frame this node
            # sent" looked true from every published metric.
            state.bump_counter("node_frames_rate_limited")
            return  # position already updated; skip expensive queue work
        _per_node_last_enqueue[node_id] = now_m

    try:
        state.frame_queue.put_nowait((node_id or "tcp-unknown", frame))
    except asyncio.QueueFull:
        state.bump_counter("frames_dropped")
        # Rate-limit drop warnings to once per 30 s so logging doesn't
        # block the event loop under heavy load (1000+ nodes).
        if now_m - _last_drop_log > 30:
            _last_drop_log = now_m
            logging.warning("Frame queue full – %d total drops", state.frames_dropped)
            _log_event(
                "system",
                f"Frame queue saturated — {state.frames_dropped} total drops",
                "error",
                {
                    "frames_dropped": state.frames_dropped,
                    "queue_depth": state.frame_queue.qsize(),
                    "queue_max": state.frame_queue.maxsize,
                },
            )


def _apply_synthetic_adsb(msg: dict, node_id: str):
    """Fast-path for synthetic nodes: store ADS-B positions directly in state."""
    import math as _math
    import time as _time

    frame = msg.get("data", msg)
    adsb_list = frame.get("adsb")
    if not adsb_list:
        return
    _recv_s = _time.time()
    ts_ms = adsb_capture_ts_ms(frame, _recv_s)
    recv_ms = int(_recv_s * 1000)
    # Which world these positions belong to, resolved once per message: the
    # CONFIG handshake's verdict when the node is registered (it honours the
    # node's own is_synthetic claim), the prefix rule otherwise.  Claiming
    # refuses to bind a node's echoes to a candidate from the other world —
    # see known_claiming's module docstring for the decoy failure this stops.
    info = state.connected_nodes.get(node_id)
    is_synth = info["is_synthetic"] if info is not None and "is_synthetic" in info else is_synthetic_node(node_id)
    world = "sim" if is_synth else "real"
    for entry in adsb_list:
        if not isinstance(entry, dict):
            continue
        # Normalise the key: every reader of state.adsb_aircraft that
        # deduplicates or cross-references lowercases first, and the sim
        # ingest path already stores lowercased.  A node reporting uppercase
        # ICAO hexes otherwise silently loses ADS-B enrichment, EWMA
        # smoothing and coverage calibration.
        hex_code = normalize_hex_key(entry.get("hex"))
        if not hex_code:
            continue
        lat = entry.get("lat")
        lon = entry.get("lon")
        if not valid_latlon(lat, lon) or not _math.isfinite(lat) or not _math.isfinite(lon):
            continue
        rec = {
            "hex": hex_code,
            "flight": entry.get("flight", ""),
            "lat": lat,
            "lon": lon,
            "alt_baro": entry.get("alt_baro", 0),
            "gs": entry.get("gs", 0),
            "track": entry.get("track", 0),
            "last_seen_ms": ts_ms,
            # Server clock, for rules that compare this fix against another
            # server-stamped event.  last_seen_ms is the node's clock, so the
            # two are not interchangeable — see record_adsb_calibration.
            "recv_ms": recv_ms,
            "world": world,
        }
        # Derived once here, not per read: the seeding provider is called for
        # the whole cache once per frame per node.  Published only after it is
        # complete — readers snapshot this dict unlocked.
        rec.update(state.adsb_derived_fields(rec))
        adsb_store(hex_code, rec, node_id)
    state.aircraft_dirty = True
