"""CelesTrak client: element sets of the brightest satellites (GROUP=visual) as OMM CSV.

CelesTrak's usage policy (https://celestrak.org/usage-policy.php) and its GP data
formats page (https://celestrak.org/NORAD/documentation/gp-data-formats.php) ask
for the following, and this client keeps to it:

- "FORMAT=json is ~3 times the size of FORMAT=csv—please use FORMAT=csv": the
  query always names FORMAT=csv (TLE ran out of 5-digit catalogue numbers).
- gzip: every request sends ``Accept-Encoding: gzip``.
- "software should immediately stop querying when it receives any non-HTTP 200
  responses": one plain GET, no retry and no redirect followed (a 301 counts
  towards the limit of 50 errors in 2 hours just as a 403 or 404 does). Any
  answer that is not a 200 goes back to the caller as its status code.

"Only download the data you need, when you are going to use it, and only
download data once per update. For GP data, updates are once every 2 hours."
The caller owns that once-per-update schedule and the wait after a non-200;
this module fetches only when asked and never on a timer of its own.
"""

import asyncio
import csv
import io
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

import httpx
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, ValidationError

log = logging.getLogger(__name__)

BASE_URL = "https://celestrak.org"
URL_ENV = "CELESTRAK_URL"
# The whole fetch, connecting included, ends by then.
FETCH_DEADLINE_S = 10.0
_VISUAL_QUERY = "/NORAD/elements/gp.php?GROUP=visual&FORMAT=csv"
_USER_AGENT = "retina-server/1.0 (+https://github.com/offworldlabs/retina-server)"
_HEADERS = {"Accept-Encoding": "gzip", "User-Agent": _USER_AGENT}

# ASCII digits only: \d and int()/float() also take other scripts' digits, and
# int()/float() take "1_000" too.
_WHOLE_NUMBER = re.compile(r"[+-]?[0-9]+")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
# The form satellite.js json2satrec reads: it appends a Z unless one is there.
_EPOCH = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z?")


def _whole_number(value: object) -> object:
    """A CSV cell as an int: "25544" only, never "25544.5", "25544.0" or "1_000"."""
    if isinstance(value, str):
        text = value.strip()
        if not _WHOLE_NUMBER.fullmatch(text):
            raise ValueError("not a whole decimal number")
        return int(text)
    return value


def _decimal(value: object) -> object:
    """A CSV cell as a float in CelesTrak's spellings (".14332E-3", ".0007214", "0"); never nan or inf."""
    if isinstance(value, str):
        text = value.strip()
        if not _DECIMAL.fullmatch(text):
            raise ValueError("not a decimal number")
        # A value too large for a float comes out as inf, which allow_inf_nan=False rejects.
        return float(text)
    return value


def _utc_date_and_time(value: str) -> str:
    """An EPOCH kept as written, once it reads as an ISO 8601 UTC date and time that exists."""
    if not _EPOCH.fullmatch(value):
        raise ValueError("not an ISO 8601 UTC date and time")
    datetime.fromisoformat(value)  # a ValueError for a day that does not exist, such as month 13
    return value


_Int = Annotated[int, BeforeValidator(_whole_number)]
_Float = Annotated[float, BeforeValidator(_decimal)]
_Epoch = Annotated[str, AfterValidator(_utc_date_and_time)]


class SatelliteElements(BaseModel):
    """One OMM element set, keyed and typed as CelesTrak's FORMAT=json writes it."""

    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    OBJECT_NAME: str
    OBJECT_ID: str
    EPOCH: _Epoch
    MEAN_MOTION: _Float
    ECCENTRICITY: _Float
    INCLINATION: _Float
    RA_OF_ASC_NODE: _Float
    ARG_OF_PERICENTER: _Float
    MEAN_ANOMALY: _Float
    EPHEMERIS_TYPE: _Int
    CLASSIFICATION_TYPE: str
    NORAD_CAT_ID: _Int
    ELEMENT_SET_NO: _Int
    REV_AT_EPOCH: _Int
    BSTAR: _Float
    MEAN_MOTION_DOT: _Float
    MEAN_MOTION_DDOT: _Float


@dataclass(frozen=True)
class FetchResult:
    """One fetch: the status (None without an answer) and the decompressed body of a 200."""

    status: int | None
    body: bytes | None


# The pooled client and the URL it fetches, read from CELESTRAK_URL when the client was built.
_pooled: tuple[httpx.AsyncClient, str] | None = None


def _base_url_from_env() -> str:
    """CELESTRAK_URL, less a trailing slash, when it is a usable http(s) URL with no query
    or fragment, else the default.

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
    built anywhere still makes exactly the request CelesTrak asks for.
    """
    return httpx.AsyncClient(timeout=FETCH_DEADLINE_S, follow_redirects=False)


def _client_for_use() -> tuple[httpx.AsyncClient, str]:
    """The pooled client and its URL, built on first use so a deployment that never asks builds none."""
    global _pooled
    if _pooled is None:
        _pooled = (_new_client(), _base_url_from_env() + _VISUAL_QUERY)
    return _pooled


async def fetch_visual() -> FetchResult:
    """One GET of the visual group, bounded by FETCH_DEADLINE_S.

    Never retries and never follows a redirect. A non-200 answer comes back as
    its status with no body; a timeout or network error as no status at all.
    None of those raises.
    """
    client, url = _client_for_use()
    try:
        async with asyncio.timeout(FETCH_DEADLINE_S):
            response = await client.get(url, headers=_HEADERS, follow_redirects=False, timeout=FETCH_DEADLINE_S)
    except TimeoutError:
        log.warning("CelesTrak gave no answer within %g s", FETCH_DEADLINE_S)
        return FetchResult(None, None)
    except (httpx.HTTPError, OSError) as exc:
        # The class name alone: httpx puts the URL in the message.
        log.warning("CelesTrak fetch failed: %s", type(exc).__name__)
        return FetchResult(None, None)
    if response.status_code != 200:
        log.warning("CelesTrak answered status %d", response.status_code)
        return FetchResult(response.status_code, None)
    return FetchResult(200, response.content)


def parse_elements(body: bytes) -> tuple[list[SatelliteElements], int]:
    """The element sets in a CelesTrak CSV answer, and how many rows were dropped.

    A row is dropped, never repaired, when it has more or fewer fields than the
    header, or a value that does not convert to its type. A byte that is not
    UTF-8 becomes a lone surrogate, which no field accepts, so it drops only its
    own row. An empty body, or one with nothing after a byte order mark, gives
    no rows and drops none. Logs nothing: the caller logs the count.
    """
    text = body.decode("utf-8-sig", errors="surrogateescape")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    elements: list[SatelliteElements] = []
    dropped = 0
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error:  # a field over the csv module's size limit
            dropped += 1
            continue
        # DictReader fills a short row with None and files a long row's extra fields under None.
        if None in row or None in row.values():
            dropped += 1
            continue
        try:
            elements.append(SatelliteElements.model_validate(row))
        except ValidationError:
            dropped += 1
    return elements, dropped


async def aclose() -> None:
    """Close the pooled client; the next fetch builds a new one and reads CELESTRAK_URL again."""
    global _pooled
    pooled, _pooled = _pooled, None
    if pooled is not None:
        await pooled[0].aclose()
