"""Satellite element sets for the app's sky view, from one CelesTrak query kept in the database.

The query (GROUP=visual, clients/celestrak.py) is stored in the provider_snapshots
table under KEY, together with the earliest time it may be fetched again
(services/provider_snapshots.py). A request is answered from that stored copy at
once. When the copy is due, the request starts one refresh in the background
and still answers from what is stored; only a request that finds no copy it may
serve (nothing stored, or a copy older than SKY_SATELLITES_UNAVAILABLE_S) waits
for the refresh, up to SKY_SATELLITES_FIRST_WAIT_S. Nothing fetches on a timer.

Requests in this process share one refresh task, and the fetch lease on the row
keeps every other process, and this one after a restart, from fetching inside
the same window. A request that finds the copy not due reads the row and writes
nothing.

Logs carry counts and status codes only: no URL, no body content and no
exception text.
"""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clients import celestrak
from clients.celestrak import FetchResult, SatelliteElements
from config import constants
from services import provider_snapshots
from services.provider_snapshots import Snapshot

log = logging.getLogger(__name__)

ENABLED_ENV = "SKY_SATELLITES_ENABLED"
KEY = "celestrak:visual"
_LEASE_LOST = "Satellite refresh outcome dropped: lease lost"


class SkySatellitesAnswer(BaseModel):
    """What GET /api/auth/me/sky/satellites answers.

    `fetched_at` is when the stored copy arrived, ISO 8601 UTC to the second with
    a Z, and null whenever `available` is false.
    """

    available: bool
    stale: bool
    fetched_at: str | None
    source: Literal["CelesTrak"] = "CelesTrak"
    satellites: list[SatelliteElements]


def _clock() -> datetime:
    """Now, aware UTC; tests replace it."""
    return datetime.now(UTC)


# The sessions every snapshot store call uses; None is the server's database.
_maker: async_sessionmaker[AsyncSession] | None = None

# The refresh running in this process, if any: every request that finds the copy due shares it.
_inflight: asyncio.Task[None] | None = None
# The element sets of the stored copy parsed last, keyed by that copy's fetched_at.
_parsed: tuple[datetime, list[SatelliteElements]] | None = None


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV) == "1"


def off_answer() -> SkySatellitesAnswer:
    return SkySatellitesAnswer(available=False, stale=False, fetched_at=None, satellites=[])


def _due(snapshot: Snapshot | None, now: datetime) -> bool:
    """Whether a process may fetch now: the condition try_lease applies, read without writing."""
    if snapshot is None:
        return True
    leased = snapshot.lease_until is not None and snapshot.lease_until > now
    return snapshot.next_fetch_at <= now and not leased


def _start_refresh() -> None:
    """Start the refresh unless one is running. No await between the check and the start."""
    global _inflight
    if _inflight is None:
        _inflight = asyncio.create_task(_refresh())
        _inflight.add_done_callback(_forget)


def _forget(task: asyncio.Task[None]) -> None:
    global _inflight
    if _inflight is task:  # a reset may have replaced it
        _inflight = None


async def _refresh() -> None:
    """Fetch the query if this process takes the lease, and record the outcome. Never raises."""
    try:
        # A holder that dies mid-fetch records nothing, and the lease lapses after
        # SKY_SATELLITES_LEASE_S: an outcome nobody knows waits as a timeout does.
        token = await provider_snapshots.try_lease(KEY, _clock(), constants.SKY_SATELLITES_LEASE_S, maker=_maker)
        if token is None:
            return  # another process holds it, or the row stopped being due since it was read
        result = await celestrak.fetch_visual()
        await _record(result, _clock(), token)
    except Exception as exc:
        # A database error: the lease, if taken, lapses as a dead holder's does.
        log.warning("Satellite refresh failed: %s", type(exc).__name__)


async def _record(result: FetchResult, at: datetime, token: datetime) -> None:
    """Store a fetch's outcome and the time the key is due again, under the lease `token` names.

    When the lease lapsed mid-fetch and another process took it, a failure is
    dropped. A success still counted at CelesTrak, so the store keeps its copy
    if that is newer and its window if that ends later; no record moves the
    schedule earlier.

    CelesTrak (https://celestrak.org/usage-policy.php): "Only download the data
    you need, when you are going to use it, and only download data once per
    update. For GP data, updates are once every 2 hours." A second download of
    the same query inside that window gets a 403, and 50 errors (301, 403, 404)
    in 2 hours get the server firewalled. "software should immediately stop
    querying when it receives any non-HTTP 200 responses", and on a 500 or 503
    "All requests should stop for at least 15 minutes".
    """
    if result.status == 200 and result.body is not None:
        elements, dropped = celestrak.parse_elements(result.body)
        if elements:
            next_at = at + timedelta(seconds=constants.SKY_SATELLITES_REFRESH_S)
            if not await provider_snapshots.record_success(
                KEY, result.body, at, next_at, lease_until=token, maker=_maker
            ):
                log.warning("Satellite refresh lease lost; its copy was kept if newer")
                return
            _remember(at, elements)
            if dropped:
                log.warning("CelesTrak answer stored, %d rows dropped", dropped)
            return
        # The download counted all the same, so the next waits a whole window; the stored copy stays.
        log.warning("CelesTrak answer held no element set, %d rows dropped", dropped)
        wait_s = constants.SKY_SATELLITES_REFRESH_S
    elif result.status is None or result.status >= 500:
        wait_s = constants.SKY_SATELLITES_FAILED_RETRY_S
    else:
        wait_s = constants.SKY_SATELLITES_REFUSED_RETRY_S
    if not await provider_snapshots.record_failure(
        KEY, result.status, at + timedelta(seconds=wait_s), lease_until=token, maker=_maker
    ):
        log.warning(_LEASE_LOST)


def _remember(fetched_at: datetime, elements: list[SatelliteElements]) -> None:
    global _parsed
    _parsed = (fetched_at, elements)


def _elements(fetched_at: datetime, body: bytes) -> list[SatelliteElements]:
    """The stored copy's element sets, parsed once per copy rather than once per request."""
    global _parsed
    if _parsed is None or _parsed[0] != fetched_at:
        _parsed = (fetched_at, celestrak.parse_elements(body)[0])
    return _parsed[1]


def _answer(snapshot: Snapshot | None, now: datetime) -> SkySatellitesAnswer:
    if snapshot is None or snapshot.body is None or snapshot.fetched_at is None:
        return off_answer()
    age = now - snapshot.fetched_at
    if age > timedelta(seconds=constants.SKY_SATELLITES_UNAVAILABLE_S):
        return off_answer()
    return SkySatellitesAnswer(
        available=True,
        stale=age > timedelta(seconds=constants.SKY_SATELLITES_STALE_S),
        fetched_at=snapshot.fetched_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        satellites=_elements(snapshot.fetched_at, snapshot.body),
    )


async def satellites() -> SkySatellitesAnswer:
    """The stored element sets, with a refresh started in the background when they are due.

    Only a request that finds no copy it may serve (nothing stored, or a copy
    older than SKY_SATELLITES_UNAVAILABLE_S) waits, for this process's refresh
    and at most SKY_SATELLITES_FIRST_WAIT_S, so the first request after a quiet
    week answers from the copy it fetched. When another process holds the lease,
    or the key is not due yet, there is no refresh here to wait for, and the
    answer is the off one.
    """
    if not enabled():
        return off_answer()
    snapshot = await provider_snapshots.read(KEY, maker=_maker)
    if _due(snapshot, _clock()):
        _start_refresh()
    answer = _answer(snapshot, _clock())
    task = _inflight
    # The answer is unavailable exactly when there is no copy it may serve.
    if task is not None and not answer.available:
        # asyncio.wait never cancels what it waits on, so, as under asyncio.shield,
        # the refresh outlives a request that stops waiting or goes away.
        await asyncio.wait({task}, timeout=constants.SKY_SATELLITES_FIRST_WAIT_S)
        answer = _answer(await provider_snapshots.read(KEY, maker=_maker), _clock())
    return answer


def reset() -> None:
    """Drop the running refresh and the parsed copy; the schedule stays in the database. Needs no running loop."""
    global _inflight, _parsed
    task, _inflight = _inflight, None
    if task is not None:
        try:
            task.cancel()
        except RuntimeError:  # its loop is already closed
            pass
    _parsed = None


async def aclose() -> None:
    """Let a running refresh finish within the fetch's own deadline, then close the client.

    A fetch cut off half way may already count as CelesTrak's one download in
    the window, and the next one, after its lease lapsed, would get a 403. So it
    is given the time the fetch is bounded by before it is cancelled.
    """
    global _inflight
    task, _inflight = _inflight, None
    if task is not None:
        await asyncio.wait({task}, timeout=celestrak.FETCH_DEADLINE_S)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await celestrak.aclose()
