"""How anomaly alerts are configured.

Every value is read from the environment on each call: main.py loads
backend/.env after the service imports, so a value read at import would miss it.

A value that is not usable reads as its default, with a warning that names the
variable and never the value, which can hold anything. The watcher reads these
every few seconds, so each variable and value is warned about once per process.
"""

import logging
import math
import os
from collections.abc import Callable

from services import push_config

logger = logging.getLogger(__name__)

ENABLED_ENV = "ANOMALY_ALERTS_ENABLED"
INCLUDE_SYNTHETIC_ENV = "ANOMALY_ALERTS_INCLUDE_SYNTHETIC"
TYPES_ENV = "ANOMALY_ALERT_TYPES"

# The types the tracker flags today (libs/retina-tracker, track.py's anomaly
# checks), and "unspecified" for a flag that names no type.
KNOWN_TYPES = frozenset(
    {
        "supersonic",
        "sustained_orbit",
        "position_mismatch",
        "instant_acceleration",
        "instant_direction_change",
        "altitude_jump",
        "anomalous_acceleration",
        "identity_swap",
        "long_hover",
        "unspecified",
    }
)

_warned: set[tuple[str, str]] = set()


def _warn_once(name: str, raw: str, message: str, *args: object) -> None:
    if (name, raw) in _warned:
        return
    _warned.add((name, raw))
    logger.warning(message, *args)


def enabled() -> bool:
    """Whether this deployment runs anomaly alerts. Exactly `1`, nothing else."""
    return os.environ.get(ENABLED_ENV, "") == "1"


def active() -> bool:
    """Whether alerts run at all: ANOMALY_ALERTS_ENABLED and push notifications
    both on. Otherwise the watcher does not start and the routes store nothing."""
    return enabled() and push_config.enabled()


def include_synthetic() -> bool:
    """Whether objects only the synthetic fleet sees alert too
    (ANOMALY_ALERTS_INCLUDE_SYNTHETIC). Exactly `1`, nothing else."""
    return os.environ.get(INCLUDE_SYNTHETIC_ENV, "") == "1"


def alert_types() -> frozenset[str] | None:
    """The anomaly types that alert, from ANOMALY_ALERT_TYPES (a comma list, case
    ignored), or None for every type."""
    raw = os.environ.get(TYPES_ENV, "")
    if not raw.strip():
        return None
    names = frozenset(name.strip().lower() for name in raw.split(",")) - {""}
    if not names:
        _warn_once(TYPES_ENV, raw, "%s lists no type, so every type alerts", TYPES_ENV)
        return None
    unknown = names - KNOWN_TYPES
    if unknown:
        # Kept: a type the tracker adds later can be listed before this module
        # knows it.
        _warn_once(TYPES_ENV, raw, "%s lists %d type(s) the tracker does not flag today; kept", TYPES_ENV, len(unknown))
    return names


def _float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(text)
    return value


def _int(text: str) -> int:
    # Digits only: "2.5" is a typo, not a cap of 2.
    if not (text.isascii() and text.isdigit()):
        raise ValueError(text)
    return int(text)


def _setting[T: (int, float)](name: str, default: T, parse: Callable[[str], T], usable: Callable[[T], bool]) -> T:
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        value = parse(raw.strip())
    except ValueError:
        pass
    else:
        if usable(value):
            return value
    _warn_once(name, raw, "%s does not hold a usable value, using %s", name, default)
    return default


def horizon_s() -> float:
    """How far ahead an object's path is predicted (ANOMALY_ALERT_HORIZON_S): ten
    minutes by default, an hour at most."""
    return _setting("ANOMALY_ALERT_HORIZON_S", 600.0, _float, lambda s: 0 < s <= 3600)


#: The most steps one predicted path takes after its first point. An alert row
#: stores its path, and the shortest step over the longest horizon would make
#: it 3601 points long.
MAX_PATH_STEPS = 360


def step_s() -> float:
    """The time between two points of a predicted path (ANOMALY_ALERT_STEP_S),
    10 s by default. Never shorter than horizon_s() / MAX_PATH_STEPS, so a path
    has at most 361 points."""
    return max(_setting("ANOMALY_ALERT_STEP_S", 10.0, _float, lambda s: 1 <= s <= 600), horizon_s() / MAX_PATH_STEPS)


def min_elevation_deg() -> float:
    """How high above the horizon an object has to be to count as visible
    (ANOMALY_ALERT_MIN_ELEVATION_DEG), 3 degrees by default."""
    return _setting("ANOMALY_ALERT_MIN_ELEVATION_DEG", 3.0, _float, lambda d: 0 <= d < 90)


def max_range_km() -> float:
    """The farthest an object can be and still count as visible
    (ANOMALY_ALERT_MAX_RANGE_KM), 20 km by default, which is about where the eye
    still picks out an airliner. An account's own distance limit stays within it."""
    return _setting("ANOMALY_ALERT_MAX_RANGE_KM", 20.0, _float, lambda km: 0 < km <= 200)


def live_stale_s() -> float:
    """How old a live location can get before it is ignored and deleted
    (ANOMALY_ALERT_LIVE_STALE_S), six hours by default."""
    return _setting("ANOMALY_ALERT_LIVE_STALE_S", 21600.0, _float, lambda s: 60 <= s <= 604800)


def cooldown_s() -> float:
    """The least time between two alerts to one account about one object, across
    its episodes (ANOMALY_ALERT_COOLDOWN_S), an hour by default."""
    return _setting("ANOMALY_ALERT_COOLDOWN_S", 3600.0, _float, lambda s: 0 <= s <= 604800)


def hourly_cap() -> int:
    """The most alerts one account gets in any hour (ANOMALY_ALERT_HOURLY_CAP),
    3 by default. A whole number."""
    return _setting("ANOMALY_ALERT_HOURLY_CAP", 3, _int, lambda n: 1 <= n <= 100)


def episode_gap_s() -> float:
    """How long an object can drop out of the anomalous set without ending its
    episode (ANOMALY_ALERT_EPISODE_GAP_S), five minutes by default."""
    return _setting("ANOMALY_ALERT_EPISODE_GAP_S", 300.0, _float, lambda s: 0 < s <= 86400)


def scan_interval_s() -> float:
    """How often the watcher looks for anomalous objects
    (ANOMALY_ALERT_SCAN_INTERVAL_S), every 5 s by default."""
    return _setting("ANOMALY_ALERT_SCAN_INTERVAL_S", 5.0, _float, lambda s: 1 <= s <= 300)


def read_window_s() -> float:
    """How long after an alert its prediction can still be read
    (ANOMALY_ALERT_READ_WINDOW_S), half an hour by default."""
    return _setting("ANOMALY_ALERT_READ_WINDOW_S", 1800.0, _float, lambda s: 60 <= s <= 86400)
