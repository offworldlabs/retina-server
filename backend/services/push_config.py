"""How push notifications to node owners are configured, and what one is.

Every value is read from the environment on each call: main.py loads
backend/.env after the service imports, so a value read at import would miss it.
"""

import math
import os
from dataclasses import dataclass
from urllib.parse import urljoin

ENABLED_ENV = "PUSH_NOTIFICATIONS_ENABLED"

DEFAULT_PUSH_URL = "https://exp.host/--/api/v2/push/send"


def enabled() -> bool:
    """Whether this deployment sends push notifications. Exactly `1`, nothing else."""
    return os.environ.get(ENABLED_ENV, "") == "1"


def push_url() -> str:
    """Where messages are sent: EXPO_PUSH_URL, or Expo's own endpoint."""
    return os.environ.get("EXPO_PUSH_URL", "").strip() or DEFAULT_PUSH_URL


def receipts_url() -> str:
    """Where receipts are read: EXPO_PUSH_RECEIPTS_URL, or `getReceipts` beside
    the push URL, which is where Expo serves it and where a stand-in set by
    EXPO_PUSH_URL alone has to answer."""
    return os.environ.get("EXPO_PUSH_RECEIPTS_URL", "").strip() or urljoin(push_url(), "getReceipts")


def access_token() -> str | None:
    """The bearer token for Expo's API from EXPO_ACCESS_TOKEN, or None to send
    without one. A credential: never logged."""
    return os.environ.get("EXPO_ACCESS_TOKEN", "").strip() or None


def _seconds(name: str, default: float) -> float:
    # A typo must not stop pushes or make them constant, so anything that is
    # not a finite, non-negative number of seconds reads as the default.
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def receipt_delay_s() -> float:
    """How long a ticket waits before its receipt is asked for (PUSH_RECEIPT_DELAY_S).

    15 minutes by default, which is when Expo recommends asking.
    """
    return _seconds("PUSH_RECEIPT_DELAY_S", 900.0)


def offline_cooldown_s() -> float:
    """The least time between two "offline" pushes to one account about one node
    (PUSH_OFFLINE_COOLDOWN_S), an hour by default."""
    return _seconds("PUSH_OFFLINE_COOLDOWN_S", 3600.0)


@dataclass(frozen=True)
class PushNote:
    """One notification for one account. The sender fans it out to the account's
    live tokens."""

    user_id: str
    title: str
    body: str
    data: dict[str, str]
    #: The Android notification channel it shows in. The app creates each one;
    #: Android shows nothing sent to a channel the app has not created.
    channel_id: str = "node-status"
    #: Seconds Expo and the platforms may hold it for a device that is offline,
    #: then drop it. None leaves each platform's own default.
    ttl: int | None = None
