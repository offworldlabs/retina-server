"""Ask Mender on a schedule whether it still accepts MENDER_PAT.

Registration is the only other thing that uses the token, and it alerts
(`mender_unreachable`) only when a node tries to register. A fleet that
registers a node every week or two can therefore sit for days behind a token
Mender has stopped accepting, and nobody hears about it until a new board fails
to come up. A token stops working early when it is deleted, or when the Mender
user who made it is removed from the tenant, which revokes every token that user
made. Nothing about the token itself changes when that happens, so the only way
to find out is to ask Mender.

Every MENDER_TOKEN_CHECK_INTERVAL_S (default 900, `0` switches it off), with the
first check FIRST_CHECK_DELAY_S after start, this alerts:

- `mender_token_rejected` when Mender answers the token 401 or 403. Every
  registration is refused until the token is replaced.
- `mender_token_expiring` when the token's own `exp` claim is less than
  EXPIRY_WARNING_S away, or already past. The claim is read without checking the
  signature: it is the date Mender issued, not something to trust for access.

As the health monitor does, each is re-sent every cycle while it holds (so at
most once per ALERT_COOLDOWN_S), and `resolved:<type>` is sent once when it
clears. Replacing the token means restarting the server, which forgets what was
firing, so after a fix the alert simply stops.

Any other answer, or none at all, says nothing about the token. It is logged
and leaves the rejected alert as it was, neither re-sent nor resolved. Mender
being down is registration's `mender_unreachable` to report, when it matters.

Returns at once unless registration reads Mender's API, MENDER_SOURCE `api`
(the default) or `shadow`, with a MENDER_PAT set. In `mirror` mode the token is
not used.
"""

import asyncio
import base64
import binascii
import json
import logging
import math
import os
import time
from datetime import UTC, datetime, timedelta

from core import state
from core.mender_mirror import mender_source
from services import alerting, mender

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 900.0
FIRST_CHECK_DELAY_S = 60.0
EXPIRY_WARNING_S = 14 * 86400.0

REJECTED = "mender_token_rejected"
EXPIRING = "mender_token_expiring"


def interval_s() -> float:
    """MENDER_TOKEN_CHECK_INTERVAL_S, or the default when unset or unusable.

    Read per call, for the reason services/health.py gives for its thresholds:
    main.py loads backend/.env after its imports. Zero or less switches the
    check off. A value that is not a finite number falls back to the default
    rather than switching the check off: a typo should not silence the alert.
    """
    raw = os.getenv("MENDER_TOKEN_CHECK_INTERVAL_S", "").strip()
    if not raw:
        return DEFAULT_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        logger.warning("malformed MENDER_TOKEN_CHECK_INTERVAL_S=%r, using %ss", raw, DEFAULT_INTERVAL_S)
        return DEFAULT_INTERVAL_S
    return value


def applies() -> bool:
    """Whether registration reads Mender's API with a token this can check."""
    return mender_source() in ("api", "shadow") and bool(os.getenv("MENDER_PAT"))


def token_expiry(token: str) -> datetime | None:
    """The `exp` claim of a JWT, unverified, or None when there is none to read."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return datetime.fromtimestamp(float(claims["exp"]), UTC)
    except (binascii.Error, ValueError, TypeError, KeyError, OverflowError, OSError):
        # ValueError covers undecodable JSON and UTF-8 too. A token this cannot
        # read is still checked against Mender; only the date warning is lost.
        return None


def _expiry_message(expires: datetime, now: datetime) -> str:
    when = expires.strftime("%Y-%m-%d %H:%M UTC")
    if expires <= now:
        return f"MENDER_PAT expired at {when}. Every node registration is refused until it is replaced."
    days = (expires - now) / timedelta(days=1)
    return (
        f"MENDER_PAT expires at {when}, in {days:.0f} day(s). Replace it in backend/.env "
        "before then, or every node registration will be refused."
    )


async def run_check(active: set[str], now: datetime | None = None) -> set[str]:
    """Check the token once, send what is firing and what cleared, and return
    what is firing now. `active` is what was firing after the last check.
    """
    now = now or datetime.now(UTC)
    # type -> message to send, or None to keep it firing without sending.
    firing: dict[str, str | None] = {}

    expires = token_expiry(os.getenv("MENDER_PAT", ""))
    if expires is not None and expires - now <= timedelta(seconds=EXPIRY_WARNING_S):
        firing[EXPIRING] = _expiry_message(expires, now)

    try:
        status: int | None = await mender.token_status()
    except mender.MenderUnreachable as exc:
        logger.warning("mender token check: no answer from Mender (%s)", exc)
        status = None
    if status in (401, 403):
        firing[REJECTED] = (
            f"Mender answered MENDER_PAT with status {status}, so every node registration is refused. "
            "A token that has not expired is refused like this when it was deleted, or when the Mender "
            "user who made it was removed from the tenant. Make a new one, put it in backend/.env and "
            "recreate the server."
        )
    elif status != 200:
        if status is not None:
            logger.warning("mender token check: Mender answered %s, which says nothing about the token", status)
        if REJECTED in active:
            firing[REJECTED] = None

    for alert_type, message in firing.items():
        if message is not None:
            severity = "critical" if alert_type == REJECTED else "warning"
            alerting.send_alert(alert_type, message, {"severity": severity})
    for alert_type in active - firing.keys():
        alerting.send_alert(f"resolved:{alert_type}", f"Resolved: {alert_type}", {"severity": "info"})
    return set(firing)


async def mender_token_check_task() -> None:
    if not applies():
        return
    if interval_s() <= 0:
        logger.warning("mender token check is off (MENDER_TOKEN_CHECK_INTERVAL_S=0)")
        return
    active: set[str] = set()
    await asyncio.sleep(min(FIRST_CHECK_DELAY_S, interval_s()))
    while True:
        try:
            active = await run_check(active)
            state.task_last_success["mender_token_check"] = time.time()
        except Exception:
            state.bump_task_error("mender_token_check")
            logger.exception("Mender token check failed")
        wait = interval_s()
        if wait <= 0:
            return
        await asyncio.sleep(wait)
