"""How much of its radio's data each node processes.

A frame is worked out from `cpi_s` seconds of samples and stamped with the end
of them, so one stamped later than `cpi_s` after the frame before it left out
the samples in between. Over many frames, the seconds processed against the
seconds passed are the share of the radio's data the node processes.

Only two frames in a row are compared: of one boot, `seq` one apart, both under
the active configuration. A jump in `seq` is frames that were lost on their way
here, and more than MAX_GAP_S between two is a radio that was off, which
availability counts.

A low share is not a fault by itself. A node whose processing takes longer than
`cpi_s` sits near 50% for good, and a frame the node's own poll of blah2 missed
has no `seq` of its own, so it counts as data lost too. Compare a node with
itself. A polled radar's frames carry no `seq`, so it has no share.

Kept by the hour, by the server's clock: a node's own may be wrong or step.
"""

import threading
from typing import NamedTuple

from services import node_sites

HOUR_S = 3600
MAX_GAP_S = 60.0
# A share of less time than this says little, and is not given.
MIN_MEASURED_S = 3600.0
# A day is recorded up to six hours after it ends (services/tasks/fleet_history).
KEEP_HOURS = 30


class _Frame(NamedTuple):
    boot_id: str | None
    config_version: int | None
    seq: int
    t_ms: float


# The frame workers count, the event loop reads and forgets, and the snapshot
# is saved from a thread of its own.
_lock = threading.Lock()
# node_id -> its last frame. Not kept across a restart: the next one starts over.
_last: dict[str, _Frame] = {}
# node_id -> epoch hour -> seconds processed and seconds passed.
_hours: dict[str, dict[int, list[float]]] = {}


def _reset_for_tests() -> None:
    with _lock:
        _last.clear()
        _hours.clear()


def count_radio_frame(node_id: str, frame: dict, now: float) -> None:
    """Count a queued frame against the one before it. A node's frames have to
    come in the order it sent them, as they do on the frame workers."""
    seq, t_ms, version = frame.get("seq"), frame.get("timestamp"), frame.get("config_version")
    if not isinstance(seq, int) or not isinstance(t_ms, (int, float)):
        return
    cpi_s = node_sites.cpi_under(node_id, version)
    this = _Frame(frame.get("boot_id"), version, seq, t_ms)
    with _lock:
        before = _last.pop(node_id, None)
        if not cpi_s:
            return
        _last[node_id] = this
        if before is None or (before.boot_id, before.config_version, before.seq + 1) != this[:3]:
            return
        passed = (t_ms - before.t_ms) / 1000
        if not 0 < passed <= MAX_GAP_S:
            return
        hour = int(now // HOUR_S)
        hours = _hours.setdefault(node_id, {})
        if hour not in hours:
            for old in [h for h in hours if not hour - KEEP_HOURS < h < hour]:
                del hours[old]
            hours[hour] = [0.0, 0.0]
        hours[hour][0] += min(cpi_s, passed)
        hours[hour][1] += passed


def share(node_id: str, first_hour: int) -> float | None:
    """The share, 0 to 1, over the 24 hours from this epoch hour on. None with
    less than MIN_MEASURED_S measured in them."""
    with _lock:
        counted = [both for h, both in _hours.get(node_id, {}).items() if 0 <= h - first_hour < 24]
        processed, passed = sum(p for p, _ in counted), sum(p for _, p in counted)
    return processed / passed if passed >= MIN_MEASURED_S else None


def latest_share(node_id: str, now: float) -> float | None:
    """The share over the last 24 hours, the hour in progress being one."""
    return share(node_id, int(now // HOUR_S) - 23)


def node_ids() -> set[str]:
    with _lock:
        return _last.keys() | _hours.keys()


def forget(node_id: str) -> None:
    with _lock:
        _last.pop(node_id, None)
        _hours.pop(node_id, None)


def to_state() -> dict[str, list[list[float]]]:
    """Every node's hours, as the state snapshot keeps them."""
    with _lock:
        return {node_id: [[h, *both] for h, both in hours.items()] for node_id, hours in _hours.items()}


def restore(saved: dict[str, list[list[float]]]) -> None:
    with _lock:
        _hours.clear()
        _hours.update(
            {node_id: {int(h): [done, passed] for h, done, passed in rows} for node_id, rows in saved.items()}
        )
