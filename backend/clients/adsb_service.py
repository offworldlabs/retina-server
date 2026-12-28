"""adsb-service client: ADSBHub traffic from adsb.retina.fm, in adsb.lol's point shape.

API: https://adsb.retina.fm/v2/point/{lat}/{lon}/{radius_nm} (radius capped at
250 nm), answering tar1090 aircraft objects under ``ac`` and the answer's own
build time, in epoch ms, under ``now``.  The service allows 2 requests a second
per IP, burst 10, and answers 429 with Retry-After beyond that.  This client
holds the process-wide budget (services/adsb_budget.py), so every caller in the
process shares one pace and a 429 to any of them holds back all of them.
"""

import logging
import math
import os
import time

import httpx

from config.constants import ADSB_BUDGET_PENALTY_MAX_S, ADSB_CAPTURE_MAX_SKEW_S, is_num
from services import adsb_budget
from services.adsb_budget import AdsbBudget, RateLimited
from services.adsb_regions import is_position_absent, is_usable
from services.id_utils import is_transponder_hex, normalize_hex_key

log = logging.getLogger(__name__)

BASE_URL = "https://adsb.retina.fm"
URL_ENV = "ADSB_SERVICE_URL"
_TIMEOUT_S = 4.0
_USER_AGENT = "retina-server/1.0 (+https://github.com/offworldlabs/retina-server)"
# Used when a 429 names no wait in seconds.
DEFAULT_RETRY_AFTER_S = 5.0


def parse_point_response(body: dict, recv_s: float) -> list[dict]:
    """One point answer as rows carrying an absolute ``captured_ms``.

    ``seen_pos`` is an age against the answer's ``now``, so the capture time is
    ``now`` less it, bounded by our own receipt: a server clock running ahead
    must not date a fix in our future, where every age gate reads it as fresh.
    A row without ``seen_pos`` has no capture time at all and is dropped rather
    than dated from the poll.  A ``now`` behind receipt is believed, however
    far, up to ADSB_CAPTURE_MAX_SKEW_S: an answer served from an old build
    really is that old, and dating it from receipt would pass its rows as
    fresh.  Past that bound it is garbage (a ``now`` in seconds, say), and
    receipt stands in for it.

    An aircraft on the ground is dropped: adsb.lol reports ``alt_baro`` as
    "ground" and adsb.retina.fm as 0, and a parked aircraft is a decoy for
    zero-Doppler clutter, not something a node can see in the air.
    """
    now_ms = body.get("now")
    recv_ms = recv_s * 1000.0
    base_ms = recv_ms
    if is_num(now_ms) and not isinstance(now_ms, bool) and recv_ms - now_ms <= ADSB_CAPTURE_MAX_SKEW_S * 1000:
        base_ms = min(now_ms, recv_ms)
    rows = []
    for ac in body.get("ac") or []:
        if not isinstance(ac, dict):
            continue
        hexn = normalize_hex_key(ac.get("hex"))
        lat, lon, seen_pos = ac.get("lat"), ac.get("lon"), ac.get("seen_pos")
        # bool is an int to is_num, and a true seen_pos is not an age.
        if not is_transponder_hex(hexn) or isinstance(seen_pos, bool) or not is_num(seen_pos):
            continue
        if not is_usable(lat, lon) or is_position_absent(lat, lon):
            continue
        alt_baro = ac.get("alt_baro")
        if not is_num(alt_baro) or alt_baro <= 0:
            continue
        gs, track = ac.get("gs"), ac.get("track")
        row = {
            "hex": hexn,
            "flight": (ac.get("flight") or "").strip(),
            "lat": lat,
            "lon": lon,
            "alt_baro": alt_baro,
            "gs": ac.get("gs", 0),
            "track": ac.get("track", 0),
            "captured_ms": int(base_ms - seen_pos * 1000.0),
        }
        # The poller reads gs and track as 0 when the source has none; a reader
        # that must tell that from a real 0 looks for these keys, set only then.
        if isinstance(gs, bool) or not is_num(gs):
            row["speed_known"] = False
        if isinstance(track, bool) or not is_num(track):
            row["heading_known"] = False
        # Registration, aircraft type and vertical rate (ft/min) ride along only
        # where the source row has them.
        for key, source in (("registration", "r"), ("type", "t")):
            text = ac.get(source)
            if isinstance(text, str) and text.strip():
                row[key] = text.strip()
        baro_rate = ac.get("baro_rate")
        if is_num(baro_rate) and not isinstance(baro_rate, bool):
            row["baro_rate"] = baro_rate
        rows.append(row)
    return rows


def _base_url_from_env() -> str:
    """ADSB_SERVICE_URL when it is a usable http(s) URL, else the default.

    A bad value is named but never quoted: a URL may carry credentials.
    """
    raw = os.environ.get(URL_ENV, "").strip()
    if not raw:
        return BASE_URL
    try:
        url = httpx.URL(raw)
    except httpx.InvalidURL:
        url = None
    if url is None or url.scheme not in ("http", "https") or not url.host:
        log.warning("%s is not a usable http(s) URL, using the default", URL_ENV)
        return BASE_URL
    return raw


class AdsbServiceClient:
    """Point queries against adsb-service over one pooled connection."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str | None = None,
        budget: AdsbBudget | None = None,
        reserve: int = 0,
    ):
        self._budget = budget if budget is not None else adsb_budget.shared
        self._reserve = reserve  # tokens of the budget this client leaves to callers that queue
        self._http = httpx.AsyncClient(
            base_url=base_url if base_url is not None else _base_url_from_env(),
            timeout=_TIMEOUT_S,
            headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
            transport=transport,
        )

    def admits(self) -> bool:
        """Whether the budget would serve ``fetch_point`` now; takes nothing from it."""
        return self._budget.admits(self._reserve)

    async def fetch_point(self, lat: float, lon: float, radius_nm: int) -> list[dict]:
        """Aircraft within ``radius_nm`` of a point.

        Raises RateLimited on a 429, or without a request when the budget is
        closed, its next slot is too far off or this client's reserve is not met.
        """
        await self._budget.acquire(reserve=self._reserve)
        resp = await self._http.get(f"/v2/point/{lat}/{lon}/{radius_nm}")
        recv_s = time.time()
        if resp.status_code == 429:
            retry_after_s = _retry_after_s(resp.headers.get("Retry-After"))
            self._budget.penalize(retry_after_s)
            # No URL, position or cell here: this is what tells an operator why the plane list went stale.
            log.warning(
                "adsb-service answered 429, holding every request for %.0f s",
                min(retry_after_s, ADSB_BUDGET_PENALTY_MAX_S),
            )
            raise RateLimited(retry_after_s)
        resp.raise_for_status()
        return parse_point_response(resp.json(), recv_s)

    async def aclose(self) -> None:
        await self._http.aclose()


def _retry_after_s(value: str | None) -> float:
    """Retry-After in seconds; the HTTP-date form and anything unreadable wait the default."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER_S
    return seconds if math.isfinite(seconds) and seconds >= 0 else DEFAULT_RETRY_AFTER_S
