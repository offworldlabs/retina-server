"""The anomaly log: one event each time a target starts carrying an anomaly flag.

Two writers feed `state.anomaly_log`:

- the simulator's ground truth (routes/sim_ingest.py): an aircraft the
  simulation itself marked anomalous, logged once when it first arrives so;
- the published feed (services/tasks/aircraft_flush.py): every aircraft the
  tracker or solver flagged, logged once per anomaly type when the flag first
  appears on it. Before this, a real target's flag lived only on the live map
  and in the tracks archive, and the log was simulation-only.

Feed events are read from the payloads the flush has already published, not
from the pipeline: the real-only feed has had private nodes redacted and is
all-real evidence, so an event logged from it says no more than that feed
already said, and can be served to the callers that feed is served to.

Every event carries `fleet` ("real" or "synthetic") and `source` ("tracker"
for feed flags, "simulator" for ground truth). Events restored from a snapshot
written before these fields existed are simulator events, so a missing fleet
reads as synthetic.

Each fleet keeps its own `ANOMALY_LOG_MAX` most recent events, so a busy
simulation cannot push the real record out of the log.

All functions here expect `state.anomaly_lock` to be held.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from core import state

FLEETS = ("real", "synthetic")

# A (hex, type) flag that disappears from the feed and comes back within this
# long is the same episode: a coasting or briefly dropped entry, not a new
# anomaly.  Longer than that and it is logged again.
ANOMALY_RELOG_GAP_S = 300.0

# (hex, anomaly type) -> wall time the flag was last seen in the feed.
_last_seen: dict[tuple[str, str], float] = {}


def fleet_of(event: dict) -> str:
    return event.get("fleet") or "synthetic"


def append_event(event: dict) -> None:
    """Append `event`, dropping its fleet's oldest event past the cap."""
    state.anomaly_log.append(event)
    fleet = fleet_of(event)
    count = sum(1 for e in state.anomaly_log if fleet_of(e) == fleet)
    if count <= state.ANOMALY_LOG_MAX:
        return
    excess = count - state.ANOMALY_LOG_MAX
    kept = []
    for e in state.anomaly_log:
        if excess and fleet_of(e) == fleet:
            excess -= 1
            continue
        kept.append(e)
    state.anomaly_log[:] = kept


def _round(v, ndigits: int):
    return round(v, ndigits) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _feed_event(ac: dict, atype: str, fleet: str, now: float) -> dict:
    refs = ac.get("contributing_node_refs") or ([ac["node_ref"]] if ac.get("node_ref") else [])
    return {
        "hex": ac.get("hex"),
        "ts": round(now, 1),
        "lat": _round(ac.get("lat"), 5),
        "lon": _round(ac.get("lon"), 5),
        "alt_baro": ac.get("alt_baro") if isinstance(ac.get("alt_baro"), (int, float)) else None,
        "reason": atype,
        "anomaly_types": sorted(ac.get("anomaly_types") or []),
        "position_source": ac.get("position_source"),
        "node_refs": list(refs),
        "fleet": fleet,
        "source": "tracker",
        "flagged_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
    }


def _flagged(aircraft: list[dict]):
    for ac in aircraft:
        hex_code = ac.get("hex")
        if not hex_code or not ac.get("is_anomalous"):
            continue
        types = ac.get("anomaly_types") or []
        # The flag with no type carried a reason nobody named; it is still an
        # anomaly on the map, so it is still one in the log.
        for atype in types or ["unspecified"]:
            yield hex_code, atype, ac


def record_feed_flags(public_out: dict, real_out: dict, now: float | None = None) -> int:
    """Log each flag that has newly appeared on a published aircraft.

    `real_out` is the real-only feed, `public_out` the full redacted one; an
    aircraft flagged in the full feed but absent from the real-only one is
    synthetic (or a solve that is not all-real evidence).  Returns the number
    of events logged.
    """
    now = time.time() if now is None else now
    real_aircraft = real_out.get("aircraft", [])
    real_keys = set()
    logged = 0
    for fleet, aircraft in (("real", real_aircraft), ("synthetic", public_out.get("aircraft", []))):
        for hex_code, atype, ac in _flagged(aircraft):
            key = (hex_code, atype)
            if fleet == "real":
                real_keys.add(key)
            elif key in real_keys:
                continue
            if key not in _last_seen:
                append_event(_feed_event(ac, atype, fleet, now))
                logged += 1
            _last_seen[key] = now
    for key in [k for k, seen in _last_seen.items() if now - seen > ANOMALY_RELOG_GAP_S]:
        del _last_seen[key]
    return logged


def _reset_for_tests() -> None:
    _last_seen.clear()
