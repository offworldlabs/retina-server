"""Upcoming rocket launches for the app's sky view, from one Launch Library 2 query kept in the database.

The query (the next 50 upcoming launches, clients/launch_library.py) is stored
in the provider_snapshots table under KEY, together with the earliest time it
may be fetched again (services/provider_snapshots.py). A request is answered
from that stored copy at once, cut to the launches whose NET falls between an
hour ago and seven days ahead. When the copy is due, the request starts one
refresh in the background and still answers from what is stored; only a
request that finds no copy it may serve (nothing stored, or a copy older than
SKY_LAUNCHES_UNAVAILABLE_S) waits for the refresh, up to SKY_LAUNCHES_FIRST_WAIT_S.
Nothing fetches on a timer.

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

from clients import launch_library
from clients.launch_library import FetchResult, Launch
from config import constants
from services import provider_snapshots
from services.provider_snapshots import Snapshot

log = logging.getLogger(__name__)

ENABLED_ENV = "SKY_LAUNCHES_ENABLED"
KEY = "ll2:upcoming"

_LEASE_LOST = "Launch refresh outcome dropped: lease lost"


class SkyLaunchesAnswer(BaseModel):
    """What GET /api/auth/me/sky/launches answers.

    `fetched_at` is when the stored copy arrived, ISO 8601 UTC to the second with
    a Z, and null whenever `available` is false. `launches` are sorted by NET,
    then id.
    """

    available: bool
    stale: bool
    fetched_at: str | None
    source: Literal["Launch Library 2 (The Space Devs)"] = "Launch Library 2 (The Space Devs)"
    launches: list[Launch]


def _clock() -> datetime:
    """Now, aware UTC; tests replace it."""
    return datetime.now(UTC)


# The sessions every snapshot store call uses; None is the server's database.
_maker: async_sessionmaker[AsyncSession] | None = None

# The refresh running in this process, if any: every request that finds the copy due shares it.
_inflight: asyncio.Task[None] | None = None
# The launches of the stored copy parsed last, each with its NET as a time, sorted
# by NET then id, keyed by that copy's fetched_at.
_parsed: tuple[datetime, list[tuple[datetime, Launch]]] | None = None


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV) == "1"


def off_answer() -> SkyLaunchesAnswer:
    return SkyLaunchesAnswer(available=False, stale=False, fetched_at=None, launches=[])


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
        # SKY_LAUNCHES_LEASE_S: an outcome nobody knows waits as a failure does.
        token = await provider_snapshots.try_lease(KEY, _clock(), constants.SKY_LAUNCHES_LEASE_S, maker=_maker)
        if token is None:
            return  # another process holds it, or the row stopped being due since it was read
        result = await launch_library.fetch_upcoming()
        await _record(result, _clock(), token)
    except Exception as exc:
        # A database error: the lease, if taken, lapses as a dead holder's does.
        log.warning("Launch refresh failed: %s", type(exc).__name__)


def _wait_after_failure_s(result: FetchResult) -> float:
    """How long a failed fetch keeps the key from being fetched again.

    Launch Library 2 allows 15 requests an hour without a key; past that it
    answers 429. A 429's Retry-After is honoured, but never shortens the
    15 minutes every other failure waits, and is capped at a day.
    """
    if result.status == 429 and result.retry_after_s is not None:
        return max(
            min(result.retry_after_s, constants.SKY_LAUNCHES_RETRY_AFTER_CAP_S), constants.SKY_LAUNCHES_FAILED_RETRY_S
        )
    return constants.SKY_LAUNCHES_FAILED_RETRY_S


async def _record(result: FetchResult, at: datetime, token: datetime) -> None:
    """Store a fetch's outcome and the time the key is due again, under the lease `token` names.

    A 200 with an empty results list is stored: an empty week is a real answer.
    A 200 whose body is not Launch Library 2's answer at all, or whose every
    result is dropped, counts as a failure and keeps the stored copy: a list
    none of which reads is no empty week, and storing it would put an empty
    answer in place of the last good one. When the lease lapsed mid-fetch and
    another process took it, a failure is dropped; a success still counted
    against the hourly limit, so the store keeps its copy if that is newer and
    its window if that ends later. No record moves the schedule earlier.
    """
    if result.status == 200 and result.body is not None:
        try:
            launches, dropped = launch_library.parse_launches(result.body)
        except ValueError:
            log.warning("Launch Library 2 answer held no launch list")
        else:
            if launches or not dropped:
                next_at = at + timedelta(seconds=constants.SKY_LAUNCHES_REFRESH_S)
                if not await provider_snapshots.record_success(
                    KEY, result.body, at, next_at, lease_until=token, maker=_maker
                ):
                    log.warning("Launch refresh lease lost; its copy was kept if newer")
                    return
                _remember(at, launches)
                if dropped:
                    log.warning("Launch Library 2 answer stored, %d launches dropped", dropped)
                return
            log.warning("Launch Library 2 answer not stored, all %d launches dropped", dropped)
    wait_s = _wait_after_failure_s(result)
    if not await provider_snapshots.record_failure(
        KEY, result.status, at + timedelta(seconds=wait_s), lease_until=token, maker=_maker
    ):
        log.warning(_LEASE_LOST)


def _by_net(launches: list[Launch]) -> list[tuple[datetime, Launch]]:
    # The client writes every NET as UTC with a Z, which fromisoformat reads back aware.
    timed = [(datetime.fromisoformat(launch.net), launch) for launch in launches]
    timed.sort(key=lambda pair: (pair[0], pair[1].id))
    return timed


def _remember(fetched_at: datetime, launches: list[Launch]) -> None:
    global _parsed
    _parsed = (fetched_at, _by_net(launches))


def _launches(fetched_at: datetime, body: bytes) -> list[tuple[datetime, Launch]]:
    """The stored copy's launches, parsed once per copy rather than once per request."""
    global _parsed
    if _parsed is None or _parsed[0] != fetched_at:
        try:
            launches = launch_library.parse_launches(body)[0]
        except ValueError:  # only a launch list is ever stored as a success
            launches = []
        _parsed = (fetched_at, _by_net(launches))
    return _parsed[1]


def _answer(snapshot: Snapshot | None, now: datetime) -> SkyLaunchesAnswer:
    if snapshot is None or snapshot.body is None or snapshot.fetched_at is None:
        return off_answer()
    age = now - snapshot.fetched_at
    if age > timedelta(seconds=constants.SKY_LAUNCHES_UNAVAILABLE_S):
        return off_answer()
    earliest = now - timedelta(seconds=constants.SKY_LAUNCHES_WINDOW_BEFORE_S)
    latest = now + timedelta(seconds=constants.SKY_LAUNCHES_WINDOW_AFTER_S)
    return SkyLaunchesAnswer(
        available=True,
        stale=age > timedelta(seconds=constants.SKY_LAUNCHES_STALE_S),
        fetched_at=snapshot.fetched_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        launches=[launch for net, launch in _launches(snapshot.fetched_at, snapshot.body) if earliest <= net <= latest],
    )


async def launches() -> SkyLaunchesAnswer:
    """The stored week of launches, with a refresh started in the background when they are due.

    Only a request that finds no copy it may serve (nothing stored, or a copy
    older than SKY_LAUNCHES_UNAVAILABLE_S) waits, for this process's refresh and
    at most SKY_LAUNCHES_FIRST_WAIT_S, so the first request after a quiet day
    answers from the copy it fetched. When another process holds the lease, or
    the key is not due yet, there is no refresh here to wait for, and the answer
    is the off one.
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
        await asyncio.wait({task}, timeout=constants.SKY_LAUNCHES_FIRST_WAIT_S)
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

    A fetch cut off half way may already count against the hourly limit, so it
    is given the time the fetch is bounded by before it is cancelled.
    """
    global _inflight
    task, _inflight = _inflight, None
    if task is not None:
        await asyncio.wait({task}, timeout=launch_library.FETCH_DEADLINE_S)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await launch_library.aclose()
