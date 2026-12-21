"""Launch Library 2 client: the next upcoming rocket launches, from The Space Devs.

Launch Library 2 (https://thespacedevs.com/llapi, and its FAQ at
https://github.com/TheSpaceDevs/Tutorials/blob/main/faqs/faq_LL2.md) says "You
can make 15 requests an hour without a key" and asks for a descriptive
User-Agent. This client keeps to it:

- every request names this server in its User-Agent and sends
  ``Accept-Encoding: gzip``;
- one plain GET, no retry and no redirect followed: any answer that is not a 200
  goes back to the caller as its status code, and a 429 with the wait its
  Retry-After asks for.

The caller owns the schedule (at most one fetch every 15 minutes, kept across
restarts) and the wait after a failure; this module fetches only when asked and
never on a timer of its own.

The query asks for the next 50 launches by NET (the earliest time a launch may
go): on 2026-12-11 the 50 reached seven weeks ahead, far past the week the app
shows.
"""

import asyncio
import email.utils
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from pydantic import BaseModel

log = logging.getLogger(__name__)

BASE_URL = "https://ll.thespacedevs.com"
URL_ENV = "LAUNCH_LIBRARY_URL"
# The whole fetch, connecting included, ends by then.
FETCH_DEADLINE_S = 10.0
_UPCOMING_QUERY = "/2.3.0/launches/upcoming/?format=json&limit=50&mode=normal&ordering=net"
_USER_AGENT = "retina-server/1.0 (+https://github.com/offworldlabs/retina-server)"
_HEADERS = {"Accept-Encoding": "gzip", "User-Agent": _USER_AGENT}

# Retry-After as delay-seconds (RFC 9110 section 10.2.3): ASCII digits only.
_DELAY_SECONDS = re.compile(r"[0-9]+")


class Launch(BaseModel):
    """One upcoming launch as the app is given it.

    Times are ISO 8601 UTC to the second with a Z. `status` is Launch Library 2's
    abbreviation ("Go", "TBC", "TBD", "Success"). `rocket` is the launcher's full
    name, `mission_orbit` the target orbit's name; either is null when the
    answer has none, and so is `location_name`.

    `net_precision` is Launch Library 2's name for how exact `net` is, as given:
    "Second", "Minute", "Hour", "Day", "Month", "Quarter 1" to "Quarter 4",
    "Year" and others. Only "Second" and "Minute" make `net` the launch time;
    with any other name `net` is a placeholder inside that span, and null means
    the answer gave no precision, so `net` is not known to be exact either.
    """

    id: str
    name: str
    net: str
    net_precision: str | None
    window_start: str
    window_end: str
    status: str
    pad_name: str
    pad_lat: float
    pad_lon: float
    location_name: str | None
    rocket: str | None
    mission_orbit: str | None


@dataclass(frozen=True)
class FetchResult:
    """One fetch: the status (None without an answer), the decompressed body of a 200,
    and the seconds a 429's Retry-After asks to wait (None without a readable one)."""

    status: int | None
    body: bytes | None
    retry_after_s: float | None = None


# The pooled client and the URL it fetches, read from LAUNCH_LIBRARY_URL when the client was built.
_pooled: tuple[httpx.AsyncClient, str] | None = None


def _base_url_from_env() -> str:
    """LAUNCH_LIBRARY_URL, less a trailing slash, when it is a usable http(s) URL with no
    query or fragment, else the default.

    A bad value is named but never quoted: a URL may carry credentials.
    """
    raw = os.environ.get(URL_ENV, "").strip()
    if not raw:
        return BASE_URL
    try:
        url = httpx.URL(raw)
    except httpx.InvalidURL:
        url = None
    # The query is appended to the value as text, so a "?" or "#" in it, even one
    # with nothing after it (which parses as an empty, falsy query or fragment),
    # would move the query's path into the query or fragment and request "/".
    if url is None or url.scheme not in ("http", "https") or not url.host or "?" in raw or "#" in raw:
        log.warning("%s is not a usable http(s) URL, using the default", URL_ENV)
        return BASE_URL
    return raw.rstrip("/")


def _new_client() -> httpx.AsyncClient:
    """The one place a client is built; a test returns one on httpx.MockTransport from here.

    Headers, redirects and the timeout go on each request instead, so a client
    built anywhere still makes exactly the request Launch Library 2 is sent.
    """
    return httpx.AsyncClient(timeout=FETCH_DEADLINE_S, follow_redirects=False)


def _client_for_use() -> tuple[httpx.AsyncClient, str]:
    """The pooled client and its URL, built on first use so a deployment that never asks builds none."""
    global _pooled
    if _pooled is None:
        _pooled = (_new_client(), _base_url_from_env() + _UPCOMING_QUERY)
    return _pooled


def _http_date(text: str) -> datetime | None:
    """An HTTP date as an aware UTC time, or None when it does not read as one."""
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    # A "-0000" zone comes back naive; HTTP dates are always GMT.
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when


def _retry_after_s(response: httpx.Response) -> float | None:
    """The seconds a Retry-After header asks to wait, as delay-seconds or an HTTP date.

    A date is counted from the answer's own Date header when it has a readable
    one, so a skew between the two clocks neither stretches nor shortens the
    wait, and from this server's clock otherwise; a date already past is 0.
    None when the header is missing or reads as neither form.
    """
    raw = response.headers.get("Retry-After", "").strip()
    if _DELAY_SECONDS.fullmatch(raw):
        return float(raw)  # a number too large for a float is inf, which the caller caps
    until = _http_date(raw)
    if until is None:
        return None
    sent = _http_date(response.headers.get("Date", "")) or datetime.now(UTC)
    return max(0.0, (until - sent).total_seconds())


async def fetch_upcoming() -> FetchResult:
    """One GET of the upcoming launches, bounded by FETCH_DEADLINE_S.

    Never retries and never follows a redirect. A non-200 answer comes back as
    its status with no body, a 429 with its Retry-After in seconds; a timeout or
    network error as no status at all. None of those raises.
    """
    client, url = _client_for_use()
    try:
        async with asyncio.timeout(FETCH_DEADLINE_S):
            response = await client.get(url, headers=_HEADERS, follow_redirects=False, timeout=FETCH_DEADLINE_S)
    except TimeoutError:
        log.warning("Launch Library 2 gave no answer within %g s", FETCH_DEADLINE_S)
        return FetchResult(None, None)
    except (httpx.HTTPError, OSError) as exc:
        # The class name alone: httpx puts the URL in the message.
        log.warning("Launch Library 2 fetch failed: %s", type(exc).__name__)
        return FetchResult(None, None)
    if response.status_code == 429:
        log.warning("Launch Library 2 answered status 429")
        return FetchResult(429, None, _retry_after_s(response))
    if response.status_code != 200:
        log.warning("Launch Library 2 answered status %d", response.status_code)
        return FetchResult(response.status_code, None)
    return FetchResult(200, response.content)


def _field(value: object, *path: str) -> object:
    """The value at `path` through nested JSON objects, or None where a step is missing or not an object."""
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _text(value: object) -> str | None:
    """A string with something in it, as given; None for anything else."""
    return value if isinstance(value, str) and value.strip() else None


def _required_text(value: object) -> str:
    text = _text(value)
    if text is None:
        raise ValueError("missing text")
    return text


def _utc_time(value: object) -> str:
    """An ISO 8601 time with a zone, as UTC to the second with a Z.

    A time with no zone is refused rather than guessed: it could be anyone's
    local time.
    """
    if not isinstance(value, str):
        raise ValueError("not a time")
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError("a time with no zone")
    # astimezone raises OverflowError past year 9999; isoformat keeps a 4-digit year.
    return when.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def _coordinate(value: object, limit: float) -> float:
    """A JSON number within -limit..limit as a float.

    bool is an int to Python and never a coordinate. The range check also turns
    away nan, inf (json.loads reads both) and an int too large for a float.
    """
    if isinstance(value, bool) or not isinstance(value, int | float) or not -limit <= value <= limit:
        raise ValueError("not a coordinate")
    return float(value)


def _launch(result: object) -> Launch:
    """One entry of an answer's "results" as a Launch; ValueError or OverflowError when a
    field the Launch needs is missing or mistyped.

    The rocket is the launcher configuration's full name ("Falcon 9 Block 5"),
    else its short name ("Falcon 9"). A result with no mission, which Launch
    Library 2 sends as null, has no orbit, and neither has one whose orbit
    Launch Library 2 names "Unknown". A precision that is missing or has no
    name is null; it never drops the result.
    """
    configuration = _field(result, "rocket", "configuration")
    orbit = _text(_field(result, "mission", "orbit", "name"))
    return Launch(
        id=_required_text(_field(result, "id")),
        name=_required_text(_field(result, "name")),
        net=_utc_time(_field(result, "net")),
        net_precision=_text(_field(result, "net_precision", "name")),
        window_start=_utc_time(_field(result, "window_start")),
        window_end=_utc_time(_field(result, "window_end")),
        status=_required_text(_field(result, "status", "abbrev")),
        pad_name=_required_text(_field(result, "pad", "name")),
        pad_lat=_coordinate(_field(result, "pad", "latitude"), 90),
        pad_lon=_coordinate(_field(result, "pad", "longitude"), 180),
        location_name=_text(_field(result, "pad", "location", "name")),
        rocket=_text(_field(configuration, "full_name")) or _text(_field(configuration, "name")),
        mission_orbit=None if orbit == "Unknown" else orbit,
    )


def parse_launches(body: bytes) -> tuple[list[Launch], int]:
    """The launches in a Launch Library 2 answer, in its order, and how many results were dropped.

    A result is dropped, never repaired, when its id, name, net, window start or
    end, status abbreviation or pad name is missing or not text, or its pad
    latitude or longitude is not a number within range. Raises ValueError when
    the body is not JSON or holds no "results" list: that is not Launch Library
    2's answer at all. A list with no results is an answer, an empty one. Logs
    nothing: the caller logs the count.
    """
    try:
        answer = json.loads(body)  # a JSONDecodeError or UnicodeDecodeError is a ValueError
    except RecursionError as exc:
        raise ValueError("nested too deeply to read") from exc
    results = _field(answer, "results")
    if not isinstance(results, list):
        raise ValueError("no results list")
    launches: list[Launch] = []
    dropped = 0
    for result in results:
        try:
            launches.append(_launch(result))
        except (ValueError, OverflowError):  # pydantic's ValidationError is a ValueError
            dropped += 1
    return launches, dropped


async def aclose() -> None:
    """Close the pooled client; the next fetch builds a new one and reads LAUNCH_LIBRARY_URL again."""
    global _pooled
    pooled, _pooled = _pooled, None
    if pooled is not None:
        await pooled[0].aclose()
