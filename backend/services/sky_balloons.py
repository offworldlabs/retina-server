"""Live weather balloons (radiosondes) for the app's sky view, from an in-memory mirror of SondeHub's feed.

The mirror is one MQTT connection (clients/sondehub.py) shared by every app
user, and it runs only while they ask. A request starts it when none runs. A
request that finds nothing live held waits for that connection's first batch,
until SKY_BALLOONS_FIRST_WAIT_S after the connection started; after that, or
once it has delivered, nobody waits. Every request is answered from the latest
frame held per sonde. Once nobody has asked for SKY_BALLOONS_IDLE_S the
connection closes at its next batch or ping and the frames are dropped. A
failed connection is not retried by itself: the next request after the backoff
opens a new one, and until then the frames it left are served as stale. Once no
batch has arrived for SKY_BALLOONS_LIVE_S, the next request or batch drops them
with the batch times. So with nobody asking there is no upstream traffic at
all. SondeHub: "Rather than having each client connect to SondeHub directly
consider running a proxy/mirror of the data for your users".

A frame is held as the few telemetry values the answer serves; the uploader
fields every frame carries (callsign, position, antenna) are never kept. The
asking place is used for the distance only: it is never stored, logged or sent
upstream. Logs carry counts and exception class names only.

Everything runs on one event loop, so the state below needs no lock, and
`_clock()` is its only time source.
"""

import asyncio
import logging
import math
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel

from clients import sondehub
from config import constants
from services.geo import haversine_km

log = logging.getLogger(__name__)

ENABLED_ENV = "SKY_BALLOONS_ENABLED"
RANGE_ENV = "SKY_BALLOONS_RANGE_KM"
ATTRIBUTION = "Radiosonde data from SondeHub, CC BY-SA 2.0"
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_MAX_SERIAL_CHARS = 32
_PRUNE_EVERY = timedelta(minutes=1)


class Balloon(BaseModel):
    """One live sonde's latest frame; `time` is the frame's GPS time, ISO 8601 UTC with a Z."""

    serial: str
    type: str | None
    lat: float
    lon: float
    alt_m: float
    vel_v_ms: float | None
    vel_h_ms: float | None
    heading_deg: float | None
    time: str


class SkyBalloonsAnswer(BaseModel):
    """What POST /api/auth/me/sky/balloons answers.

    `fetched_at` is when the last batch arrived, ISO 8601 UTC with a Z, or null
    when none has in the last SKY_BALLOONS_LIVE_S, after the connection closed
    for being idle, or after a reset. `balloons` are nearest first.
    """

    available: bool
    stale: bool
    fetched_at: str | None
    attribution: str
    balloons: list[Balloon]


@dataclass(frozen=True, slots=True)
class _Frame:
    serial: str
    type: str | None
    lat: float
    lon: float
    alt: float
    vel_v: float | None
    vel_h: float | None
    heading: float | None
    time: datetime


def _clock() -> datetime:
    """Now, aware UTC; tests replace it."""
    return datetime.now(UTC)


# The running connection, if any; requests start one only when this is None.
_task: asyncio.Task[None] | None = None
# Set by the first batch of the running connection, for a request waiting on an empty mirror.
_first_batch: asyncio.Future[None] | None = None
_frames: dict[str, _Frame] = {}
_last_ask: datetime | None = None
_first_batch_at: datetime | None = None  # of the running connection
# Requests wait for the running connection's first batch until then at the latest.
_first_wait_until: datetime | None = None
_last_batch_at: datetime | None = None  # None once it is older than SKY_BALLOONS_LIVE_S
_pruned_at: datetime | None = None
# No connection is opened before this time; None once a connection closed for being idle.
_next_attempt: datetime | None = None
_backoff_s: float = 0.0  # 0 until the first failure, and again after a connection closed for being idle
_refused = 0  # frames of new sondes refused while the mirror was full, since the last log


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV) == "1"


def off_answer() -> SkyBalloonsAnswer:
    return SkyBalloonsAnswer(available=False, stale=False, fetched_at=None, attribution=ATTRIBUTION, balloons=[])


def _number(value: object) -> float | None:
    """A finite JSON number as a float; a bool, a string or anything else is None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
        # An offset that moves the time past year 1 or 9999 overflows.
        return when.astimezone(UTC) if when.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _frame(item: object, now: datetime) -> _Frame | None:
    """The values served from one telemetry dict, or None when it is not a usable frame."""
    if not isinstance(item, dict):
        return None
    serial = item.get("serial")
    if not isinstance(serial, str) or not 0 < len(serial) <= _MAX_SERIAL_CHARS:
        return None
    lat, lon, alt = _number(item.get("lat")), _number(item.get("lon")), _number(item.get("alt"))
    if lat is None or lon is None or alt is None or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return None
    when = _utc(item.get("datetime"))
    if when is None or when - now > timedelta(seconds=constants.SKY_BALLOONS_FUTURE_S):
        return None
    if now - when > timedelta(seconds=constants.SKY_BALLOONS_LIVE_S):  # dead already: no cap slot
        return None
    kind = item.get("type")
    return _Frame(
        serial=serial,
        type=kind if isinstance(kind, str) else None,
        lat=lat,
        lon=lon,
        alt=alt,
        vel_v=_number(item.get("vel_v")),
        vel_h=_number(item.get("vel_h")),
        heading=_number(item.get("heading")),
        time=when,
    )


def _prune(now: datetime) -> None:
    """Drop sondes no longer live, at most once a minute."""
    global _pruned_at, _refused
    if _pruned_at is not None and now - _pruned_at < _PRUNE_EVERY:
        return
    _pruned_at = now
    oldest = now - timedelta(seconds=constants.SKY_BALLOONS_LIVE_S)
    for serial in [s for s, f in _frames.items() if f.time < oldest]:
        del _frames[serial]
    if _refused:
        log.warning("Balloon mirror full: %d frames of new sondes refused", _refused)
        _refused = 0


def _ingest(telemetry: list[object]) -> None:
    """Keep the newest frame per sonde from one batch."""
    global _first_batch_at, _last_batch_at, _refused
    now = _clock()
    _expire(now)
    _last_batch_at = now
    if _first_batch_at is None:
        _first_batch_at = now
    if _first_batch is not None and not _first_batch.done():
        _first_batch.set_result(None)
    _prune(now)
    for item in telemetry:
        frame = _frame(item, now)
        if frame is None:
            continue
        held = _frames.get(frame.serial)
        if held is None and len(_frames) >= constants.SKY_BALLOONS_MAX_SONDES:
            _refused += 1
        elif held is None or frame.time >= held.time:
            _frames[frame.serial] = frame


def _wanted() -> bool:
    """Whether the connection stays open: the flag is on and someone asked within SKY_BALLOONS_IDLE_S."""
    if not enabled() or _last_ask is None:
        return False
    return _clock() - _last_ask < timedelta(seconds=constants.SKY_BALLOONS_IDLE_S)


def _clear_feed() -> None:
    global _first_batch_at, _last_batch_at, _pruned_at, _refused
    _frames.clear()
    _first_batch_at = _last_batch_at = _pruned_at = None
    _refused = 0


def _expire(now: datetime) -> None:
    """Drop the frames and batch times once no batch has arrived for SKY_BALLOONS_LIVE_S.

    A running connection that delivers again then counts as just started, so its
    answers are stale for SKY_BALLOONS_WARM_S: the list starts over.
    """
    if _last_batch_at is not None and now - _last_batch_at > timedelta(seconds=constants.SKY_BALLOONS_LIVE_S):
        _clear_feed()


async def _mirror() -> None:
    """One connection, from start to its end; records the backoff when it fails. Never raises
    but for a cancellation."""
    global _task, _next_attempt, _backoff_s
    started = _clock()
    try:
        await sondehub.follow(_ingest, _wanted)
    except Exception as exc:
        now = _clock()
        healthy = now - started >= timedelta(seconds=constants.SKY_BALLOONS_HEALTHY_S)
        if _backoff_s == 0 or healthy:
            _backoff_s = constants.SKY_BALLOONS_RETRY_MIN_S
        else:
            _backoff_s = min(_backoff_s * 2, constants.SKY_BALLOONS_RETRY_MAX_S)
        _next_attempt = now + timedelta(seconds=_backoff_s)
        log.warning("Balloon feed stopped: %s, next connection in %g s at the earliest", type(exc).__name__, _backoff_s)
    else:
        # Closed for being idle: nothing is held while nobody asks.
        _clear_feed()
        _backoff_s = 0.0
        _next_attempt = None
    finally:
        if _task is asyncio.current_task():  # a reset may have replaced it
            _task = None


def _start(now: datetime) -> None:
    global _task, _first_batch, _first_batch_at, _first_wait_until
    _first_batch_at = None
    _first_wait_until = now + timedelta(seconds=constants.SKY_BALLOONS_FIRST_WAIT_S)
    _first_batch = asyncio.get_running_loop().create_future()
    _task = asyncio.create_task(_mirror())


def _balloon(frame: _Frame) -> Balloon:
    return Balloon(
        serial=frame.serial,
        type=frame.type,
        lat=frame.lat,
        lon=frame.lon,
        alt_m=frame.alt,
        vel_v_ms=frame.vel_v,
        vel_h_ms=frame.vel_h,
        heading_deg=frame.heading,
        time=frame.time.strftime(_TIME_FORMAT),
    )


def _answer(lat: float, lon: float, now: datetime) -> SkyBalloonsAnswer:
    _expire(now)
    range_km = constants.parse_bounded_float_env(RANGE_ENV, 300, 50, 600)
    oldest = now - timedelta(seconds=constants.SKY_BALLOONS_LIVE_S)
    newest = now + timedelta(seconds=constants.SKY_BALLOONS_FUTURE_S)
    near: list[tuple[float, str, _Frame]] = []
    for frame in _frames.values():
        if oldest <= frame.time <= newest:
            distance = haversine_km(lat, lon, frame.lat, frame.lon)
            if distance <= range_km:
                near.append((distance, frame.serial, frame))
    near.sort(key=lambda row: (row[0], row[1]))
    last = _last_batch_at
    receiving = (
        _task is not None
        and _first_batch_at is not None
        and last is not None
        and now - _first_batch_at >= timedelta(seconds=constants.SKY_BALLOONS_WARM_S)
        and now - last <= timedelta(seconds=constants.SKY_BALLOONS_SILENT_S)
    )
    return SkyBalloonsAnswer(
        available=last is not None,  # younger than SKY_BALLOONS_LIVE_S, or _expire dropped it
        stale=not receiving,
        fetched_at=last.strftime(_TIME_FORMAT) if last is not None else None,
        attribution=ATTRIBUTION,
        balloons=[_balloon(frame) for _, _, frame in near[: constants.SKY_BALLOONS_MAX_ANSWER]],
    )


async def balloons_near(lat: float, lon: float) -> SkyBalloonsAnswer:
    """Live balloons within the range setting of (lat, lon), nearest first.

    `lat` and `lon` are already validated. With the flag off the answer is the
    off one and nothing else happens. Otherwise the request counts as an ask and
    opens the connection when none runs and the backoff allows. While nothing
    live is held and the running connection has delivered nothing, it waits for
    that connection's first batch or end, until SKY_BALLOONS_FIRST_WAIT_S after
    the connection started; so a silent feed holds up no request after that.
    """
    global _last_ask
    if not enabled():
        return off_answer()
    now = _clock()
    _expire(now)
    _last_ask = now
    if _task is None and (_next_attempt is None or now >= _next_attempt):
        _start(now)  # no await between the check and the start
    task, first_batch, until = _task, _first_batch, _first_wait_until
    if (
        task is not None
        and first_batch is not None
        and not first_batch.done()
        and _last_batch_at is None
        and until is not None
        and now < until
    ):
        # A wall clock stepped back cannot stretch the wait past SKY_BALLOONS_FIRST_WAIT_S.
        timeout = min((until - now).total_seconds(), constants.SKY_BALLOONS_FIRST_WAIT_S)
        # asyncio.wait cancels neither, so the connection outlives a request that stops waiting.
        await asyncio.wait({task, first_batch}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    return _answer(lat, lon, _clock())


def _forget() -> asyncio.Task[None] | None:
    global _task, _first_batch, _last_ask, _next_attempt, _backoff_s, _first_wait_until
    task, _task = _task, None
    _first_batch = _last_ask = _next_attempt = _first_wait_until = None
    _backoff_s = 0.0
    _clear_feed()
    return task


def reset() -> None:
    """Drop the connection and everything held. Needs no running loop."""
    task = _forget()
    if task is not None:
        try:
            task.cancel()
        except RuntimeError:  # its loop is already closed
            pass


async def aclose() -> None:
    """Cancel the connection, wait for it to close (bounded), drop everything held, close the client."""
    task = _forget()
    if task is not None:
        task.cancel()
        await asyncio.wait({task}, timeout=sondehub.CLOSE_DEADLINE_S)
    await sondehub.aclose()
