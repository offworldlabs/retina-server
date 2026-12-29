"""Aircraft JSON flush + WebSocket broadcast — runs at ~1 Hz."""

import asyncio
import logging
import os
import time

import orjson

from config.constants import AIRCRAFT_FLUSH_INTERVAL_S
from core import state
from services import anomaly_events, node_refs, owner_feed, viewport
from services.frame_processor import build_combined_aircraft_json
from services.publication import public_aircraft_payload, without_others_private_nodes
from services.tasks.executor import task_executor

_TAR1090_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    "tar1090_data",
)


def published_bytes(payload: dict) -> bytes:
    """Serialise an already-filtered payload under its published identities.

    Substitution is the last step on every publication path.  Every filter it
    follows (the private-node redaction, the real-only filter, the per-owner
    one) matches `node_id` against a set of `node_id`, so a payload that
    reached them already carrying refs would match nothing and the feed would
    come back empty.
    """
    return orjson.dumps(node_refs.substitute_identities(payload), option=orjson.OPT_SERIALIZE_NUMPY)


def filter_payload_to_nodes(aircraft_data: dict, node_ids: set[str], *, require_all: bool = False) -> dict:
    """Build a slim WS payload containing only aircraft/arcs for `node_ids`.

    An aircraft is included if it was detected by one of these nodes directly,
    or if it's a multinode solution — or a claimed ADS-B target several nodes
    are detecting (``adsb_multi_node``, which carries no single node_id) — any
    of whose contributing nodes is ours.

    ``require_all`` asks for EVERY contributing node to be ours instead.  The
    owner feed wants "any": a solve the caller's node joined is theirs to see.
    The real-only feed wants "all": a solve is real-node evidence only when
    no synthetic node is in it (the solver no longer mixes the two kinds —
    services/solver_input_purity.py — and this keeps the feed honest about
    anything that still reaches it mixed, such as an entry minted before a
    deploy).

    Still keyed by `node_id`; callers publish it through `published_bytes`.
    """
    joined = all if require_all else any
    matched_aircraft = [
        ac
        for ac in aircraft_data.get("aircraft", [])
        if ac.get("node_id") in node_ids
        or (
            (ac.get("multinode") or ac.get("position_source") == "adsb_multi_node")
            and bool(ac.get("contributing_node_ids"))
            and joined(nid in node_ids for nid in ac.get("contributing_node_ids", []))
        )
    ]
    matched_arcs = [arc for arc in aircraft_data.get("detection_arcs", []) if arc.get("node_id") in node_ids]
    return {
        "now": aircraft_data.get("now", 0),
        "messages": len(matched_aircraft),
        "aircraft": matched_aircraft,
        "detection_arcs": matched_arcs,
        # Debug/simulation surfaces stay off the filtered feeds, same as
        # ground truth: detecting_nodes reveals the synthetic fleet's view.
        "detecting_nodes": {},
        "ground_truth": {},
        "ground_truth_meta": {},
        "anomaly_hexes": [],
    }


def owner_bytes(aircraft_data: dict, owned: set[str]) -> bytes:
    """The owner feed for one caller: `owned`'s aircraft and arcs, published.

    `aircraft_data` is the unredacted frame; the solves the caller joined are
    cut back to what they may see of other owners' nodes before publication.
    """
    return published_bytes(without_others_private_nodes(filter_payload_to_nodes(aircraft_data, owned), owned))


def _real_only_dict(aircraft_data: dict) -> dict:
    """Build a slim WS payload filtered to non-synthetic nodes only."""
    with state.connected_nodes_lock:
        real_node_ids = {nid for nid, info in state.connected_nodes.items() if not info.get("is_synthetic", True)}
    return filter_payload_to_nodes(aircraft_data, real_node_ids, require_all=True)


# Per-client send budget for one broadcast.  The sends are fanned out with
# asyncio.gather, so this is the bound on the WHOLE broadcast rather than on
# each client in turn: before the fan-out, N wedged clients cost N x 5 s of
# serialised wall time inside the flush task, and every store GC that used to
# hang off the feed build stopped with it.
WS_SEND_TIMEOUT_S = 5.0


async def _fan_out_sends(pairs: list) -> set:
    """Send each (websocket, payload) pair concurrently; return the failures.

    Returns the set of clients whose send raised or timed out — the caller
    treats them exactly as the old per-client ``except`` branch did (drop from
    the registry, then close).  Timeouts are counted separately: a send that
    raises is a client that has already gone away, a send that times out is one
    that was still holding the broadcast open.
    """
    if not pairs:
        return set()
    results = await asyncio.gather(
        *(asyncio.wait_for(ws.send_text(payload), timeout=WS_SEND_TIMEOUT_S) for ws, payload in pairs),
        return_exceptions=True,
    )
    return _failed([ws for ws, _payload in pairs], results)


async def _fan_out_frames(clients: list) -> set:
    """_fan_out_sends for the live map's sockets, each sent its viewport's frame.

    The frame is picked inside each send (services/viewport.send_frame), not
    before the gather, so a viewport the client changes while the broadcast is
    under way is the one its frame is cut to.
    """
    if not clients:
        return set()
    results = await asyncio.gather(
        *(asyncio.wait_for(viewport.send_frame(ws), timeout=WS_SEND_TIMEOUT_S) for ws in clients),
        return_exceptions=True,
    )
    return _failed(clients, results)


def _failed(clients: list, results: list) -> set:
    """The clients whose send raised or timed out, counting the timeouts."""
    stale = set()
    for ws, result in zip(clients, results):
        if isinstance(result, BaseException):
            if isinstance(result, (asyncio.TimeoutError, TimeoutError)):
                state.bump_counter("ws_send_timeouts")
            stale.add(ws)
    return stale


async def _close_all(clients) -> None:
    """Close dropped clients concurrently, ignoring every failure.

    Concurrent for the same reason the sends are: a client wedged badly enough
    to miss its send is exactly the one whose close can hang, and a serial
    close loop would just move the stall one line down.
    """
    if not clients:
        return
    await asyncio.gather(
        *(asyncio.wait_for(ws.close(), timeout=WS_SEND_TIMEOUT_S) for ws in clients),
        return_exceptions=True,
    )


def _flush_once(aircraft_data: dict) -> tuple[dict, bytes]:
    """Build one frame's published payloads and store them on state.

    This is where the public and owner paths part company.  ``aircraft_data`` is
    the whole fleet as built; ``public_data`` is the same feed with nodes whose
    owners registered them ``private`` taken out of it (services/publication.py).
    Every unauthenticated surface reads the public one — the full and real-only
    websockets, /api/radar/aircraft, the SSE stream — and the per-owner feed
    reads the unredacted one, because an owner's own private node is precisely
    what that feed exists to show them.  Splitting here rather than inside
    build_combined_aircraft_json is what makes that possible: the filter has to
    be able to see an entry before deciding the caller may have it.

    ``latest_aircraft_json`` therefore keeps the frame unredacted and
    unsubstituted; the owner filter reads it from there.

    All of them are stored on state, because a websocket that connects between
    flushes is served its opening snapshot from there (routes/streaming.py) and
    must get the same payload the broadcast would have given it. The live map's
    frames are cut, per viewport, from the real-only payload indexed here
    (services/viewport.py).
    """
    public_data = public_aircraft_payload(aircraft_data)
    # Built from the redacted dict while it still carries node_id: the
    # real-only filter matches ids against state.connected_nodes.  Serialised
    # here rather than by published_bytes, because the viewport index wants
    # the same published dict.
    real_out = node_refs.substitute_identities(_real_only_dict(public_data))
    real_bytes = orjson.dumps(real_out, option=orjson.OPT_SERIALIZE_NUMPY)
    public_out = node_refs.substitute_identities(public_data)

    state.latest_aircraft_json = aircraft_data
    state.latest_aircraft_json_public = public_out
    state.latest_aircraft_json_bytes = orjson.dumps(public_out, option=orjson.OPT_SERIALIZE_NUMPY)
    state.latest_real_aircraft_json_bytes = real_bytes
    viewport.publish(real_out, real_bytes)
    # From the published payloads, so a logged anomaly says no more than the
    # feed it was flagged in (services/anomaly_events.py).
    with state.anomaly_lock:
        anomaly_events.record_feed_flags(public_out, real_out)
    return public_out, real_bytes


async def broadcast_aircraft(aircraft_data: dict):
    """Push updated aircraft data to all connected WebSocket clients.

    All three client sets are sent to with _fan_out_sends, so the broadcast
    costs one WS_SEND_TIMEOUT_S at worst no matter how many clients are wedged,
    plus owner_feed.OWNERSHIP_WAIT_S at worst for the owners' ownership read.
    """
    public_out, real_bytes = _flush_once(aircraft_data)

    if state.ws_live_clients:
        # Each live socket is sent the frame for the viewport it named, every
        # flush, so an aircraft that left it is gone; one that has named none
        # yet is sent nothing (services/viewport.py).
        stale_live = await _fan_out_frames([ws for ws in list(state.ws_live_clients) if viewport.is_watching(ws)])
        state.ws_live_clients.difference_update(stale_live)
        for ws in stale_live:
            viewport.forget(ws)
        await _close_all(stale_live)

    if state.ws_owner_clients:
        # Ownership is read again first, for every owner connection in one
        # query, so a node released or handed on since the last frame is
        # already out of this one (services/owner_feed.py).
        await owner_feed.refresh_ownership()
        # The per-owner payload is built BEFORE the gather, not inside it: the
        # filtering is per-client CPU on the event loop either way, but doing
        # it here keeps the sends themselves concurrent.  A client whose filter
        # raises is stale without ever being sent to, which is what the old
        # try-block around both steps did.
        owner_pairs = []
        stale_owner = set()
        for ws, owned in list(state.ws_owner_clients.items()):
            try:
                owner_pairs.append((ws, owner_bytes(aircraft_data, owned).decode()))
            except Exception:
                stale_owner.add(ws)
        stale_owner |= await _fan_out_sends(owner_pairs)
        for ws in stale_owner:
            state.ws_owner_clients.pop(ws, None)
        await _close_all(stale_owner)

    if not state.ws_clients:
        return
    # The full feed (map + simulation fleet) is unauthenticated, so it is built
    # from the published payload like every other public surface: "full" here
    # means "not filtered to real nodes", not "not filtered at all".
    gt_full = public_out.get("ground_truth") or {}
    gt_slim = {hex_code: [positions[-1]] for hex_code, positions in gt_full.items() if positions}
    slim_data = {**public_out, "ground_truth": gt_slim}
    payload = orjson.dumps(slim_data, option=orjson.OPT_SERIALIZE_NUMPY).decode()
    stale = await _fan_out_sends([(ws, payload) for ws in list(state.ws_clients)])
    state.ws_clients.difference_update(stale)
    await _close_all(stale)


async def aircraft_flush_task(default_pipeline):
    """Write aircraft.json to disk and broadcast via WS at ~1 Hz."""
    async with task_executor("aircraft-flush") as run:
        while True:
            await asyncio.sleep(AIRCRAFT_FLUSH_INTERVAL_S)
            if not state.aircraft_dirty:
                continue
            state.aircraft_dirty = False
            try:

                def _build_and_serialize():
                    data = build_combined_aircraft_json(default_pipeline)
                    # The on-disk copy is the tar1090 file layout, i.e. a document
                    # meant to be handed to a viewer — so it gets the redacted
                    # payload under published identities, not the one the owner feed
                    # reads.  Nothing routes to it today; that is a reason to write
                    # the safe version now rather than to leave a true one for
                    # whoever points a webserver at this directory later.
                    disk_bytes = published_bytes(public_aircraft_payload(data))
                    aircraft_path = os.path.join(_TAR1090_DATA_DIR, "aircraft.json")
                    # tmp + os.replace: an in-place truncating write let any
                    # HTTP/tar1090 reader observe a half-written file.
                    tmp_path = aircraft_path + ".tmp"
                    with open(tmp_path, "wb") as f:
                        f.write(disk_bytes)
                    os.replace(tmp_path, aircraft_path)
                    return data

                aircraft_data = await run(_build_and_serialize)
                await broadcast_aircraft(aircraft_data)
                state.task_last_success["aircraft_flush"] = time.time()
            except Exception:
                # Asked for again: it may have been taking a node out of the
                # feed, with no frame to follow.
                state.aircraft_dirty = True
                state.bump_task_error("aircraft_flush")
                logging.exception("Aircraft flush failed")
