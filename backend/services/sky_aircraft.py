"""Aircraft above a point's horizon, answered from a cache with one entry per grid cell.

A cell (services/sky_geometry.py) is fetched upstream at its centre, at most
once per SKY_AIRCRAFT_REFRESH_S however many users ask, and each user's answer
is that cell's rows filtered by look angle.  Nothing polls: a cell is refreshed
by the first request that finds it stale, and concurrent requests share that one
fetch.  When the upstream fails the last rows are served marked stale until
SKY_AIRCRAFT_STALE_MAX_S, then the answer is "unavailable".  A cell nobody has
fetched yet costs a token of a small budget shared by every account, and a cell
over it is answered "unavailable" without a request or a cache entry.  The
upstream budget leaves the claim-candidate poller its reserve of tokens, so
under a busy poller the answer is stale or "unavailable" too; a new cell it
would refuse is answered at once and spends no token of the small budget.

The observer's position is used for the look angles and the cell lookup only.
It is never stored, and neither it nor the cell, the URL or an exception's text
is logged: httpx messages carry the URL, which holds the cell centre.
"""

import asyncio
import functools
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass

from clients.adsb_service import AdsbServiceClient, RateLimited
from config import constants
from config.constants import FT_TO_M, KNOTS_TO_MS, is_num
from services import adsb_budget
from services.sky_geometry import Cell, cell_centre, cell_of, fetch_radius_nm, look

log = logging.getLogger(__name__)

ENABLED_ENV = "SKY_AIRCRAFT_ENABLED"
_FPM_TO_MS = 0.00508  # feet per minute to metres per second

_clock = time.monotonic  # cache ages and retry times
_wall = time.time  # ages of the reported positions


@dataclass(frozen=True)
class SkyAnswer:
    """What a lookup returns; ``aircraft`` is nearest first, ``age_s`` is the age of the cell's rows."""

    available: bool
    stale: bool
    age_s: float | None
    range_km: float
    aircraft: list[dict]


@dataclass
class _Entry:
    rows: list[dict] | None  # None: nothing usable, only a retry time
    fetched_at: float
    next_try_at: float


# Least recently used last.
_cache: OrderedDict[Cell, _Entry] = OrderedDict()
# Spent once by each request that would start the first fetch of a cell; never waits.
_cold = adsb_budget.AdsbBudget(
    rate_per_s=constants.SKY_COLD_CELL_RATE_PER_S, burst=constants.SKY_COLD_CELL_BURST, max_wait_s=0.0
)
_inflight: dict[Cell, asyncio.Task] = {}
_client: AdsbServiceClient | None = None


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV) == "1"


# The settings are read per request: main.py loads backend/.env after the imports.
def _range_km() -> float:
    return constants.parse_bounded_float_env("SKY_AIRCRAFT_RANGE_KM", 100.0, 10.0, 300.0)


def _refresh_s() -> float:
    return constants.parse_bounded_float_env("SKY_AIRCRAFT_REFRESH_S", 5.0, 2.0, 30.0)


def _stale_bound_s() -> float:
    # A refresh longer than the stale limit would otherwise leave every answer unavailable.
    stale_max_s = constants.parse_bounded_float_env("SKY_AIRCRAFT_STALE_MAX_S", 60.0, 10.0, 300.0)
    return max(stale_max_s, _refresh_s())


def off_answer() -> SkyAnswer:
    return SkyAnswer(available=False, stale=False, age_s=None, range_km=_range_km(), aircraft=[])


def _client_for_use() -> AdsbServiceClient:
    """The client, built on first use so a deployment with the flag off never builds one."""
    global _client
    if _client is None:
        _client = AdsbServiceClient(reserve=constants.ADSB_BUDGET_SKY_RESERVE)
    return _client


def _store(cell: Cell, entry: _Entry) -> None:
    now, bound = _clock(), _stale_bound_s()
    # An abandoned cell would otherwise keep its rows until it is the least recently used.
    for key, old in list(_cache.items()):
        if now >= old.next_try_at and (old.rows is None or now - old.fetched_at > bound):
            del _cache[key]
    _cache[cell] = entry
    _cache.move_to_end(cell)
    while len(_cache) > constants.SKY_MAX_CELLS:
        _cache.popitem(last=False)


def _lookup(cell: Cell, now: float) -> _Entry | None:
    """The cell's entry, marked most recently used, with rows past the stale bound dropped."""
    entry = _cache.get(cell)
    if entry is None:
        return None
    _cache.move_to_end(cell)
    if entry.rows is not None and now - entry.fetched_at > _stale_bound_s():
        entry.rows = None
    if entry.rows is None and now >= entry.next_try_at:
        del _cache[cell]  # nothing to serve and no retry window left to protect
        return None
    return entry


async def _fetch(cell: Cell) -> _Entry:
    """Fetch one cell and record the outcome.  Every failure is recorded here, so the task never raises."""
    lat, lon = cell_centre(cell)
    try:
        client = _client_for_use()
        async with asyncio.timeout(constants.SKY_FETCH_DEADLINE_S):
            rows = await client.fetch_point(lat, lon, fetch_radius_nm(cell, _range_km()))
    except Exception as exc:
        # A negative window keeps a failing cell from being retried by every request.
        wait = _refresh_s()
        if isinstance(exc, RateLimited):
            # A 429's wait is capped so one bad header cannot park a cell for long.
            wait = max(wait, min(exc.retry_after_s, constants.ADSB_BUDGET_PENALTY_MAX_S))
        entry = _cache.get(cell) or _Entry(rows=None, fetched_at=0.0, next_try_at=0.0)
        entry.next_try_at = _clock() + wait
        _store(cell, entry)
        # A refresh the budget refuses is the normal state under a busy poller, about
        # one per active cell and refresh window, so it must not fill the log.
        level = logging.DEBUG if isinstance(exc, RateLimited) else logging.WARNING
        log.log(level, "aircraft refresh failed (%s), %d cells cached", type(exc).__name__, len(_cache))
        return entry
    entry = _Entry(rows=rows, fetched_at=_clock(), next_try_at=0.0)
    _store(cell, entry)
    log.debug("aircraft refreshed, %d aircraft, %d cells cached", len(rows), len(_cache))
    return entry


def _refresh(cell: Cell) -> asyncio.Task:
    """The cell's fetch task, started if none is running.  No await between the check and the start."""
    task = _inflight.get(cell)
    if task is None:
        task = _inflight[cell] = asyncio.create_task(_fetch(cell))
        task.add_done_callback(functools.partial(_forget, cell))
    return task


def _forget(cell: Cell, task: asyncio.Task) -> None:
    if _inflight.get(cell) is task:  # a reset may have replaced it
        del _inflight[cell]


def _motion(row: dict) -> tuple[float | None, float | None]:
    """(ground speed in m/s, track in degrees), each None where the source gave nothing believable."""
    gs, track = row["gs"], row["track"]
    speed = heading = None
    if row.get("speed_known") is not False and is_num(gs) and 0 <= gs <= 2000:
        speed = float(gs) * KNOTS_TO_MS
    if row.get("heading_known") is not False and is_num(track) and 0 <= track <= 360:
        heading = float(track) % 360
    return speed, heading


def _item(row: dict, altitude_m: float, azimuth: float, elevation: float, range_m: float) -> dict:
    rate = row.get("baro_rate")
    speed, track = _motion(row)
    return {
        "hex": row["hex"],
        "callsign": row["flight"] or None,
        "registration": row.get("registration"),
        "type": row.get("type"),
        "lat": float(row["lat"]),
        "lon": float(row["lon"]),
        "altitude_m": altitude_m,
        "ground_speed_ms": speed,
        "track_deg": track,
        "vertical_rate_ms": None if rate is None else rate * _FPM_TO_MS,
        "position_age_s": max(0.0, _wall() - row["captured_ms"] / 1000),
        "azimuth_deg": azimuth,
        "elevation_deg": elevation,
        "range_m": range_m,
    }


def _answer(entry: _Entry | None, now: float, lat: float, lon: float) -> SkyAnswer:
    if entry is None or entry.rows is None or now - entry.fetched_at > _stale_bound_s():
        return off_answer()
    age = now - entry.fetched_at
    range_km = _range_km()
    seen = []
    for row in entry.rows:
        altitude_m = row["alt_baro"] * FT_TO_M
        azimuth, elevation, range_m = look(lat, lon, row["lat"], row["lon"], altitude_m)
        if elevation >= 0 and range_m <= range_km * 1000:
            seen.append(_item(row, altitude_m, azimuth, elevation, range_m))
    seen.sort(key=lambda item: (item["range_m"], item["hex"]))
    return SkyAnswer(available=True, stale=age >= _refresh_s(), age_s=age, range_km=range_km, aircraft=seen)


async def _may_start_first_fetch() -> bool:
    """Whether a request that would start a cell's first fetch may, spending a cold-cell token if so.

    The upstream budget is asked first: a fetch it would refuse must not use up a
    token, or a busy poller drains the cold budget on requests that never leave.
    With no wait allowed, nothing here suspends, so no other request can start
    the cell between the check in aircraft_near and _refresh.
    """
    if not _client_for_use().admits():
        return False
    try:
        await _cold.acquire()
    except RateLimited:
        return False
    return True


async def aircraft_near(lat: float, lon: float) -> SkyAnswer:
    """Aircraft above the horizon of (lat, lon) within the range setting.

    ``lat`` and ``lon`` are already validated.  With the flag off, with no data
    younger than the stale bound, or for a new cell the cold-cell budget or the
    upstream budget refuses, the answer is the off answer.
    """
    if not enabled():
        return off_answer()
    cell = cell_of(lat, lon)
    now = _clock()
    entry = _lookup(cell, now)
    fresh = entry is not None and entry.rows is not None and now - entry.fetched_at < _refresh_s()
    if not fresh and (entry is None or now >= entry.next_try_at):
        if entry is None and cell not in _inflight and not await _may_start_first_fetch():
            log.debug("aircraft cell refused, %d cells cached", len(_cache))
            return off_answer()
        # Shielded: a caller that goes away must not cancel the fetch the others wait on.
        entry = await asyncio.shield(_refresh(cell))
        now = _clock()
    return _answer(entry, now, lat, lon)


def reset() -> None:
    """Drop the cache and the budgets' state.  Needs no running loop."""
    global _client
    for task in _inflight.values():
        try:
            task.cancel()
        except RuntimeError:  # its loop is already closed
            pass
    _inflight.clear()
    _cache.clear()
    _client = None
    adsb_budget.shared.reset()
    _cold.reset()


async def aclose() -> None:
    """Cancel running fetches and close the client, which is built again on next use."""
    global _client
    tasks = list(_inflight.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _inflight.clear()
    client, _client = _client, None
    if client is not None:
        await client.aclose()
