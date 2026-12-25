"""Tell an account about an anomalous object it could see, and where to look.

Every scan_interval_s() the watcher takes the anomalous objects of the published
frames (services/anomaly_alert_source.py), predicts each one's path
(services/anomaly_prediction.py), finds the accounts with alerts on whose
location lies in a box around that path (services/anomaly_alert_subscriptions.py),
works out from each one where the path is in its sky
(services/anomaly_visibility.py), and sends every account that will see it one
push saying where to look and when.

- Episode: an object's run in the anomalous set, gaps of up to episode_gap_s()
  included. anomaly_alert_objects keeps it, so a restart does not open a new
  one. An object whose public id replaced another's (a multinode solve re-keyed,
  AnomalousObject.predecessor_id) takes over that id's open episode and its
  alerts, so a re-key neither alerts again nor escapes the cooldown, and the
  push and the stored alert carry the id the map now shows.
- One alert per account, object and episode, claimed by an insert the unique
  key turns into nothing on a second try, except for an alert that is waiting
  (below), which that try takes up again. The same statement holds it back
  within cooldown_s() of the account's last alert about the object, across
  episodes, and past hourly_cap() alerts to the account in the last hour. An
  alert that failed counts for neither, and the alert a claim is for is never
  one of the alerts it counts.
- Lease: one process runs passes at a time, the holder of push_leases'
  "anomaly-alerts" row, which it renews each pass and loses two minutes after
  its last (services/push_watcher.take_lease).
- Claim before send: every alert a pass sends is written "sending" and
  committed before the sender sees it, so a second process, or a restart
  overlapping the old one, finds it taken and sends nothing. Claims commit in
  chunks of CLAIM_CHUNK with a short pause between, so the database's one write
  lock is never held for a whole pass and a sign-in waiting on it gets it in a
  gap, and the sender is called once, after the last chunk. One short
  transaction in between takes back the claim of an alert whose look went while
  the chunks committed, so nothing is sent from a place the account has left.
- Nothing is claimed twice: an account that has this episode's alert, is within
  the cooldown, or is at its cap is left out before its sighting is worked out,
  by one read per pass. Each claim still checks the same by itself, atomically.
- Settle: what the sender reports of a push decides its alert (core/push.py,
  Delivery), by a write that holds only while the alert is still "sending". The
  triggers of core/anomaly_alerts.py never change a status, so a push the
  sender took settles by what became of it, wherever the account went meanwhile.
  A push whose answer was lost is never sent again. One the sender could not
  hand over for a reason that may clear is sent again by the next passes,
  MAX_SENDS sends in all, and only until the last moment the object can be
  seen from the account's location (last_t). An alert that ends sent, unknown or
  failed loses its look angles with it (core/anomaly_alerts.LOOK_COLUMNS), and
  its path goes once the prediction can no longer be read (read_window_s()).

An alert's status (anomaly_alerts.status):
- sending: claimed and with the sender, or what became of it never written (the
  process stopped, the database refused the write). Never sent again.
- pending: not handed over, for a reason that may clear. With its look angles,
  the next pass sends it again while it has had fewer than MAX_SENDS sends and
  last_t is ahead, and fails it otherwise. The only status that keeps its look
  angles. Without them (its account's place changed and took them) it is
  waiting: it is never sent from angles it no longer holds, the claim takes it
  up again, keeping its id and its sends so far, once the account is in a place
  the object can be seen from, and it fails once the horizon its first sighting
  was predicted over is past.
- sent: Expo took it.
- unknown: it may have reached Expo, its answer lost. Never sent again.
- failed: refused for good, out of sends, past last_t, or waiting a whole
  horizon without a sighting. Nobody was told.

A push says where to look and when, never where the object or the account is:
it passes through Expo, Apple and Google. A log line names an object by its id
and counts, never a coordinate or an account.
"""

import asyncio
import logging
import math
import os
import secrets
import socket
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any, cast
from uuid import uuid4

import orjson
from sqlalchemy import CursorResult, Result, and_, delete, exists, func, literal, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased

from core.anomaly_alerts import (
    LOOK_COLUMNS,
    AnomalyAlert,
    AnomalyAlertLocation,
    AnomalyAlertObject,
    AnomalyAlertSetting,
)
from core.push import Delivery
from core.users import async_session_maker
from services import anomaly_alert_config as config
from services import anomaly_alert_subscriptions as subscriptions
from services import push_watcher
from services.anomaly_alert_source import AnomalousObject, AnomalySource
from services.anomaly_prediction import PathPoint, predict_path
from services.anomaly_visibility import LookStep, compass_word, sighting
from services.push_config import PushNote

logger = logging.getLogger(__name__)

SendFn = push_watcher.SendFn

LEASE_NAME = "anomaly-alerts"
# push_leases.holder's width.
_HOLDER_MAX = 64
# Nothing is evaluated until this long after the task starts: the frames have
# to publish, and the source has to gather the 20 s of fixes a climb or turn
# rate needs (anomaly_alert_source.MIN_FIT_SPAN_S), or the first paths after a
# restart would all be straight and level.
STARTUP_GRACE_S = 30.0
# An alert's push goes to the sender this many times at most.
MAX_SENDS = 3
# Alerts claimed, or settled, per transaction. A claim holds the write lock for
# a millisecond or two, so this keeps one transaction near a tenth of a second
# while a pass of hundreds still commits in a handful of them.
CLAIM_CHUNK = 50
# Between two such transactions of a pass, so a sign-in or any other writer
# waiting on the lock gets it in the gap, not only when the pass is over.
CHUNK_PAUSE_S = 0.05
# The window hourly_cap() counts over.
CAP_WINDOW_S = 3600.0
# A first visible moment no further ahead than this is "now".
NOW_WITHIN_S = 30.0
TITLE = "Anomalous object nearby"
CHANNEL_ID = "anomaly-alerts"
# The shortest degree of latitude (at the equator) and the longest of
# longitude (along the equator), in km, so a box never comes out too narrow.
_KM_PER_LAT_DEG = 110.574
_KM_PER_LON_DEG = 111.320

_SENDING = "sending"
_PENDING = "pending"
_SENT = "sent"
_UNKNOWN = "unknown"
_FAILED = "failed"
# An alert's look angles cleared, as it ends.
_NO_LOOK = dict.fromkeys(LOOK_COLUMNS)


@dataclass(frozen=True)
class _Alert:
    """An alert to send: what its push says, and its sends counting this one
    (the sends so far, for a retry not yet claimed)."""

    id: str
    user_id: str
    object_id: str
    first_t: float
    az_deg: float
    el_deg: float
    last_t: float
    attempts: int


@dataclass(frozen=True)
class _Wanted:
    """An account that will see an object, and what its alert would store."""

    object_id: str
    episode_started_at: datetime
    user_id: str
    # Where the account was when the sighting was worked out, for the claim to
    # check it still is. Never in a repr, which a log line could carry.
    lat: float = field(repr=False)
    lon: float = field(repr=False)
    first: LookStep
    last_t: float
    path_json: str


async def evaluate_once(
    now: datetime, *, started_at: datetime, holder: str, source: AnomalySource, send: SendFn
) -> bool:
    """One pass at `now` (aware UTC): prune what is past keeping, record each
    scanned object's episode, fail the retries out of time, claim each alert
    owed and each retry due, hand them to `send` in one call once every claim
    is committed (less any whose account moved meanwhile), and settle each by
    what became of it. Returns whether the pass ran, which it does only after
    the startup grace and while `holder` has the lease.
    """
    if now < started_at + timedelta(seconds=STARTUP_GRACE_S):
        return False
    if not await push_watcher.take_lease(LEASE_NAME, now, holder):
        return False
    await _prune(now)
    # Synchronous and quick: it reads frames already built, on the loop.
    objects = source.scan(now=now.timestamp(), include_synthetic=config.include_synthetic(), types=config.alert_types())
    episodes = await _record_episodes(now, objects)
    # After the episodes: a re-keyed object's retry goes out under its new id.
    due = await _due_retries(now)
    wanted = await _sightings(now, objects, episodes, await _told(now, episodes))
    claimed = await _claim(now, due, wanted)
    try:
        claimed = await _hold_back_the_moved(claimed)
    except Exception:
        await _give_back(claimed)
        raise
    if claimed:
        ts = now.timestamp()
        notes = [_note(alert, ts) for alert in claimed]
        try:
            outcomes = list(await send(notes))
        except Exception as exc:
            # The kind of failure alone: what a sender raises can carry a token.
            logger.error("Anomaly alert watcher could not send %d alerts (%s)", len(notes), type(exc).__name__)
            outcomes = [Delivery.RETRY] * len(notes)
        await _settle(now, claimed, outcomes)
    return True


async def watch_task() -> None:
    """The lifespan's task while anomaly alerts are active, the only place
    main.py starts it: a pass every scan_interval_s(), on one source that keeps
    the objects' recent fixes for the task's life.
    """
    # Here rather than with this module, which main.py imports whether or not
    # alerts are on.
    from services import push_sender

    source = AnomalySource()
    started_at = datetime.now(UTC)
    suffix = f":{os.getpid()}:{uuid4().hex[:8]}"
    # Cut from the host name, so two processes on one host never share a holder.
    holder = socket.gethostname()[: _HOLDER_MAX - len(suffix)] + suffix
    logger.info("Watching anomalous objects for alerts as %s", holder)
    while True:
        await asyncio.sleep(config.scan_interval_s())
        try:
            await evaluate_once(
                datetime.now(UTC), started_at=started_at, holder=holder, source=source, send=push_sender.deliver
            )
        except Exception as exc:
            # The kind of failure and nothing else: a database error's text
            # quotes its statement's parameters, coordinates among them.
            logger.error("Anomaly alert pass failed (%s)", type(exc).__name__)


async def purge_inactive() -> None:
    """At startup with alerts not active: delete every live location and every
    alert, which nothing reads or prunes while the watcher is off. Never raises,
    so a database that refuses it never stops the server from starting."""
    try:
        locations, alerts = await subscriptions.purge_inactive_data()
    except Exception as exc:
        logger.error("Could not delete anomaly alert data with alerts off (%s)", type(exc).__name__)
        return
    logger.info("Anomaly alerts are off: deleted %d live locations and %d alerts", locations, alerts)


def _written(result: Result[Any]) -> int:
    return cast(CursorResult, result).rowcount


def _at(t: float) -> datetime:
    return datetime.fromtimestamp(t, UTC)


async def _prune(now: datetime) -> None:
    """Delete alerts no rule reads any more, episodes past their gap, and stale
    live locations, and clear what an alert keeps of where its account was once
    nothing reads it: the path of every alert past its read window, and the look
    angles of one past it that never settled (a process that stopped between its
    claim and its settle)."""
    kept_s = max(config.cooldown_s(), CAP_WINDOW_S, config.read_window_s())
    gap = timedelta(seconds=config.episode_gap_s())
    unread = AnomalyAlert.created_at < now - timedelta(seconds=config.read_window_s())
    async with async_session_maker() as session, session.begin():
        await session.execute(delete(AnomalyAlert).where(AnomalyAlert.created_at < now - timedelta(seconds=kept_s)))
        await session.execute(delete(AnomalyAlertObject).where(AnomalyAlertObject.last_seen_at < now - gap))
        await session.execute(
            update(AnomalyAlert).where(unread, AnomalyAlert.path_json.is_not(None)).values(path_json=None)
        )
        await session.execute(
            update(AnomalyAlert)
            .where(unread, AnomalyAlert.status == _SENDING, AnomalyAlert.first_t.is_not(None))
            .values(_NO_LOOK)
        )
    await subscriptions.prune_stale_locations(now)


async def _due_retries(now: datetime) -> list[_Alert]:
    """Fail every retry out of sends, past its last_t, or still waiting for a
    sighting (no look) after the horizon its first one was predicted over, and
    return the others that hold their look, each with the sends it has had. A
    waiting one is never returned: it is claimed again by its account's next
    sighting, not sent from angles it no longer has."""
    alerts = AnomalyAlert
    horizon_over = now - timedelta(seconds=config.horizon_s())
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(alerts)
            .where(
                alerts.status == _PENDING,
                or_(
                    alerts.last_t <= now,
                    alerts.attempts >= MAX_SENDS,
                    and_(alerts.first_t.is_(None), alerts.created_at <= horizon_over),
                ),
            )
            .values(status=_FAILED, **_NO_LOOK)
        )
        rows = await session.execute(
            select(
                alerts.id,
                alerts.user_id,
                alerts.object_id,
                alerts.first_t,
                alerts.first_az_deg,
                alerts.first_el_deg,
                alerts.last_t,
                alerts.attempts,
            )
            .where(alerts.status == _PENDING, alerts.first_t.is_not(None))
            .order_by(alerts.created_at, alerts.id)
        )
        return [
            _Alert(
                row.id,
                row.user_id,
                row.object_id,
                row.first_t.timestamp(),
                row.first_az_deg,
                row.first_el_deg,
                row.last_t.timestamp(),
                row.attempts,
            )
            for row in rows
        ]


async def _record_episodes(now: datetime, objects: list[AnomalousObject]) -> dict[str, datetime]:
    """Each scanned object's episode start, recorded with it seen at `now`.

    One transaction, one row written per object. An object whose own episode
    is missing or closed takes over its predecessor's open one, with the
    predecessor's alerts, and the predecessor's row goes; a predecessor still
    scanned under its own id keeps its own.
    """
    if not objects:
        return {}
    gap = timedelta(seconds=config.episode_gap_s())
    scanned = {obj.object_id for obj in objects}
    named = scanned | {obj.predecessor_id for obj in objects if obj.predecessor_id}
    started: dict[str, datetime] = {}
    async with async_session_maker() as session, session.begin():
        table = AnomalyAlertObject.__table__
        rows = {row.object_id: row for row in await session.execute(select(table).where(table.c.object_id.in_(named)))}
        for obj in objects:
            own = rows.get(obj.object_id)
            if own is not None and now - own.last_seen_at <= gap:
                started[obj.object_id] = own.episode_started_at
                continue
            before = obj.predecessor_id
            held = rows.pop(before, None) if before and before not in scanned else None
            if held is None or now - held.last_seen_at > gap:
                started[obj.object_id] = now
                continue
            started[obj.object_id] = held.episode_started_at
            await session.execute(delete(AnomalyAlertObject).where(AnomalyAlertObject.object_id == before))
            # An alert the account already has under the new id for the same
            # episode stays under the old one: the unique key holds either way.
            await session.execute(
                update(AnomalyAlert)
                .prefix_with("OR IGNORE")
                .where(AnomalyAlert.object_id == before)
                .values(object_id=obj.object_id)
            )
        seen = sqlite_insert(AnomalyAlertObject).values(
            [{"object_id": oid, "episode_started_at": at, "last_seen_at": now} for oid, at in started.items()]
        )
        await session.execute(
            seen.on_conflict_do_update(
                index_elements=[AnomalyAlertObject.object_id],
                set_={"episode_started_at": seen.excluded.episode_started_at, "last_seen_at": now},
            )
        )
    return started


def _boxes(path: Sequence[PathPoint], range_km: float) -> list[tuple[float, float, float, float]]:
    """Boxes (min_lat, max_lat, min_lon, max_lon), min_lon <= max_lon, holding
    every point within `range_km` of the path along the ground. A slant range is
    never shorter than that, so nobody the path is visible to falls outside."""
    widen_lat = range_km / _KM_PER_LAT_DEG
    south = max(-90.0, min(p.lat for p in path) - widen_lat)
    north = min(90.0, max(p.lat for p in path) + widen_lat)
    if south <= -90.0 or north >= 90.0:
        return [(south, north, -180.0, 180.0)]
    widen_lon = range_km / (_KM_PER_LON_DEG * math.cos(math.radians(max(abs(south), abs(north)))))
    if widen_lon >= 180.0:
        return [(south, north, -180.0, 180.0)]
    # Unwrapped along the path, so one crossing the antimeridian stays one run.
    lons = [path[0].lon]
    for before, after in pairwise(path):
        lons.append(lons[-1] + (after.lon - before.lon + 180.0) % 360.0 - 180.0)
    west, east = min(lons) - widen_lon, max(lons) + widen_lon
    if east - west >= 360.0:
        return [(south, north, -180.0, 180.0)]
    start = (west + 180.0) % 360.0 - 180.0
    end = start + (east - west)
    if end <= 180.0:
        return [(south, north, start, end)]
    return [(south, north, start, 180.0), (south, north, -180.0, end - 360.0)]


def _path_json(path: Sequence[PathPoint]) -> str:
    """The predicted path as the prediction route reads it."""
    points = [{"t": p.t, "lat": p.lat, "lon": p.lon, "alt_m": p.alt_m, "sigma_m": p.sigma_m} for p in path]
    return orjson.dumps(points).decode()


async def _told(now: datetime, episodes: dict[str, datetime]) -> dict[str, set[str]]:
    """For each scanned object, the accounts a claim would refuse, as
    _claim_statement does: they have an alert for its episode that is not
    waiting, or one for the object from another episode within the cooldown that
    did not fail, or hourly_cap() alerts created in the last hour that did not
    fail, not counting the object's own episode's. One read in no write
    transaction, so a steady pass costs the write lock nothing for them. It
    never leaves out an account the claim would accept; leaving out too few only
    costs work, and _claim_statement stays the authority.
    """
    if not episodes:
        return {}
    recent = now - timedelta(seconds=config.cooldown_s())
    in_window = (AnomalyAlert.created_at > now - timedelta(seconds=CAP_WINDOW_S), AnomalyAlert.status != _FAILED)
    # Only the accounts with the cap's worth of alerts could be refused by it.
    at_cap = (
        select(AnomalyAlert.user_id)
        .where(*in_window)
        .group_by(AnomalyAlert.user_id)
        .having(func.count() >= config.hourly_cap())
    )
    async with async_session_maker() as session:
        about = await session.execute(
            select(
                AnomalyAlert.object_id,
                AnomalyAlert.user_id,
                AnomalyAlert.episode_started_at,
                AnomalyAlert.created_at,
                AnomalyAlert.status,
                AnomalyAlert.first_t,
            ).where(AnomalyAlert.object_id.in_(list(episodes)))
        )
        hour = await session.execute(
            select(AnomalyAlert.user_id, AnomalyAlert.object_id, AnomalyAlert.episode_started_at).where(
                *in_window, AnomalyAlert.user_id.in_(at_cap)
            )
        )
    told: dict[str, set[str]] = {}
    for row in about:
        if row.episode_started_at == episodes[row.object_id]:
            refused = not (row.status == _PENDING and row.first_t is None)
        else:
            refused = row.created_at > recent and row.status != _FAILED
        if refused:
            told.setdefault(row.object_id, set()).add(row.user_id)
    held: dict[str, set[tuple[str, datetime]]] = {}
    for row in hour:
        held.setdefault(row.user_id, set()).add((row.object_id, row.episode_started_at))
    for user_id, alerts in held.items():
        for object_id, episode in episodes.items():
            if len(alerts) - ((object_id, episode) in alerts) >= config.hourly_cap():
                told.setdefault(object_id, set()).add(user_id)
    return told


async def _sightings(
    now: datetime, objects: list[AnomalousObject], episodes: dict[str, datetime], told: dict[str, set[str]]
) -> list[_Wanted]:
    """Every account in reach of an object's predicted path that will see it,
    and has not been told of it (`told`, from _told())."""
    ts = now.timestamp()
    range_km = config.max_range_km()
    min_elevation = config.min_elevation_deg()
    wanted = []
    for obj in objects:
        path = predict_path(obj.state, now=ts, horizon_s=config.horizon_s(), step_s=config.step_s())
        path_json = None
        for sub in await subscriptions.candidates(_boxes(path, range_km), now=now):
            if sub.user_id in told.get(obj.object_id, ()):
                continue
            seen = sighting(path, sub.lat, sub.lon, min_elevation_deg=min_elevation, max_range_m=sub.max_range_m)
            if seen.first_visible is None:
                continue
            last_t = next(step.t for step in reversed(seen.steps) if step.visible)
            path_json = path_json or _path_json(path)
            episode = episodes[obj.object_id]
            wanted.append(
                _Wanted(obj.object_id, episode, sub.user_id, sub.lat, sub.lon, seen.first_visible, last_t, path_json)
            )
    return wanted


def _claim_statement(alert_id: str, want: _Wanted, now: datetime):
    """Insert the alert unless the account had one about the object within the
    cooldown, or has hourly_cap() in the last hour, or has this episode's; an
    episode's alert that is waiting (pending, no look, a send left) is taken up
    again instead, keeping its id and its sends so far, with this look and path.

    Only while the account still has alerts on, and is still where the sighting
    was worked out, checked by the same statement: turning them off deletes its
    alerts under the same write lock, so no alert is ever left behind for an
    account with them off, or one deleted since its location was read, and one
    whose location went or moved since is never inserted with look angles for a
    place it has left (its older alerts lose theirs in that same write, by the
    triggers of core/anomaly_alerts.py). Answers the alert's id and sends, so
    far, or nothing when the claim was refused.
    """
    mine, recent = aliased(AnomalyAlert), aliased(AnomalyAlert)
    here = or_(
        exists().where(
            AnomalyAlertLocation.user_id == want.user_id,
            AnomalyAlertLocation.lat == want.lat,
            AnomalyAlertLocation.lon == want.lon,
        ),
        exists().where(
            AnomalyAlertSetting.user_id == want.user_id,
            AnomalyAlertSetting.mode == "fixed",
            AnomalyAlertSetting.fixed_lat == want.lat,
            AnomalyAlertSetting.fixed_lon == want.lon,
        ),
    )
    still_on = exists().where(AnomalyAlertSetting.user_id == want.user_id, AnomalyAlertSetting.enabled.is_(True))
    # Neither count takes this object's own episode's alert, the one a waiting
    # alert is taken up again as: it is not another alert. For a plain insert
    # nothing changes, such an alert would conflict with it anyway.
    cooling = exists().where(
        mine.user_id == want.user_id,
        mine.object_id == want.object_id,
        mine.episode_started_at != want.episode_started_at,
        mine.created_at > now - timedelta(seconds=config.cooldown_s()),
        mine.status != _FAILED,
    )
    this_hour = (
        select(func.count())
        .select_from(recent)
        .where(
            recent.user_id == want.user_id,
            recent.created_at > now - timedelta(seconds=CAP_WINDOW_S),
            recent.status != _FAILED,
            ~and_(recent.object_id == want.object_id, recent.episode_started_at == want.episode_started_at),
        )
        .scalar_subquery()
    )
    first = want.first
    values = {
        "id": alert_id,
        "user_id": want.user_id,
        "object_id": want.object_id,
        "episode_started_at": want.episode_started_at,
        "status": _SENDING,
        "attempts": 1,
        "created_at": now,
        "first_t": _at(first.t),
        "first_az_deg": first.az_deg,
        "first_el_deg": first.el_deg,
        "first_range_m": first.range_m,
        "last_t": _at(want.last_t),
        "path_json": want.path_json,
    }
    columns = AnomalyAlert.__table__.c
    row = select(*(literal(value, columns[name].type) for name, value in values.items())).where(
        still_on, here, ~cooling, this_hour < config.hourly_cap()
    )
    claim = sqlite_insert(AnomalyAlert).from_select(list(values), row)
    return claim.on_conflict_do_update(
        index_elements=["user_id", "object_id", "episode_started_at"],
        set_={
            **{name: claim.excluded[name] for name in (*LOOK_COLUMNS, "path_json")},
            "status": _SENDING,
            "attempts": AnomalyAlert.attempts + 1,
        },
        where=and_(AnomalyAlert.status == _PENDING, AnomalyAlert.first_t.is_(None), AnomalyAlert.attempts < MAX_SENDS),
    ).returning(AnomalyAlert.id, AnomalyAlert.attempts)


async def _chunks[T](items: Sequence[T]) -> AsyncIterator[Sequence[T]]:
    """`items` in runs of CLAIM_CHUNK, one transaction each, with CHUNK_PAUSE_S
    between runs: a writer that found the lock taken tries again at intervals,
    and only a gap as long as one lets it in."""
    for start in range(0, len(items), CLAIM_CHUNK):
        if start:
            await asyncio.sleep(CHUNK_PAUSE_S)
        yield items[start : start + CLAIM_CHUNK]


async def _claim(now: datetime, due: list[_Alert], wanted: list[_Wanted]) -> list[_Alert]:
    """Claim each due retry still as it was read, and each wanted alert the
    rules allow (a waiting one taken up again counts as one), CLAIM_CHUNK to a
    transaction, every one committed before this returns and so before anything
    is sent."""
    claimed: list[_Alert] = []
    won: Counter[str] = Counter()
    try:
        async for chunk in _chunks(due):
            async with async_session_maker() as session, session.begin():
                for alert in chunk:
                    taken = await session.execute(
                        update(AnomalyAlert)
                        .where(
                            AnomalyAlert.id == alert.id,
                            AnomalyAlert.status == _PENDING,
                            AnomalyAlert.attempts == alert.attempts,
                        )
                        .values(status=_SENDING, attempts=alert.attempts + 1)
                    )
                    if _written(taken) == 1:
                        claimed.append(replace(alert, attempts=alert.attempts + 1))
        async for chunk in _chunks(wanted):
            async with async_session_maker() as session, session.begin():
                for want in chunk:
                    taken = (await session.execute(_claim_statement(secrets.token_urlsafe(16), want, now))).first()
                    if taken is not None:
                        first = want.first
                        claimed.append(
                            _Alert(
                                taken.id,
                                want.user_id,
                                want.object_id,
                                first.t,
                                first.az_deg,
                                first.el_deg,
                                want.last_t,
                                taken.attempts,
                            )
                        )
                        won[want.object_id] += 1
    except Exception:
        # The chunks already committed: a failing one rolled its own back.
        await _give_back(claimed)
        raise
    for object_id, count in won.items():
        logger.info("Anomalous object %s: %d alerts claimed", object_id, count)
    return claimed


async def _hold_back_the_moved(claimed: list[_Alert]) -> list[_Alert]:
    """`claimed` less every alert whose look went while the claims committed, its
    account having moved or its location gone: one short transaction takes each
    back to waiting, with the send it was claimed for given back, and it is
    claimed again by the sighting from where the account is now. After this only
    the send itself is open to a move, and a push the sender takes settles by
    its real outcome whatever the account did meanwhile."""
    if not claimed:
        return claimed
    async with async_session_maker() as session, session.begin():
        waiting = set(
            await session.scalars(
                update(AnomalyAlert)
                .where(
                    AnomalyAlert.id.in_([alert.id for alert in claimed]),
                    AnomalyAlert.status == _SENDING,
                    AnomalyAlert.first_t.is_(None),
                )
                .values(status=_PENDING, attempts=AnomalyAlert.attempts - 1)
                .returning(AnomalyAlert.id)
            )
        )
    if waiting:
        logger.info("%d anomaly alerts held back: their account moved while they were claimed", len(waiting))
    return [alert for alert in claimed if alert.id not in waiting]


async def _give_back(claimed: list[_Alert]) -> None:
    """After a failure between the claims and the send, with nothing handed to
    the sender: take every claimed alert still "sending" back to pending, with
    the send it was claimed for given back, so a later pass sends it as a retry,
    or from where its account is now if its look went. Never raises. Should this
    write fail as well, they stay "sending" and are never sent, as when the
    process stops between claim and settle."""
    if not claimed:
        return
    try:
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(AnomalyAlert)
                .where(AnomalyAlert.id.in_([alert.id for alert in claimed]), AnomalyAlert.status == _SENDING)
                .values(status=_PENDING, attempts=AnomalyAlert.attempts - 1)
            )
    except Exception as exc:
        logger.error(
            "Could not give back %d anomaly alerts claimed before a failure (%s)", len(claimed), type(exc).__name__
        )


def _note(alert: _Alert, now: float) -> PushNote:
    """The alert's push as of `now`: where to look, how high, and how soon."""
    ahead = alert.first_t - now
    where = f"Look {compass_word(alert.az_deg)}, about {5 * math.floor(alert.el_deg / 5 + 0.5)}° up"
    body = f"{where}, now" if ahead <= NOW_WITHIN_S else f"{where}, in about {math.ceil(ahead / 60)} min"
    data = {
        "type": "anomaly_alert",
        "alert_id": alert.id,
        "object_id": alert.object_id,
        "az": f"{alert.az_deg:.1f}",
        "el": f"{alert.el_deg:.1f}",
        "t": str(math.floor(alert.first_t)),
    }
    # Dropped once the object can no longer be seen, a minute at the least.
    ttl = max(60, math.ceil(alert.last_t - now))
    return PushNote(alert.user_id, TITLE, body, data, channel_id=CHANNEL_ID, ttl=ttl)


async def _settle(now: datetime, claimed: list[_Alert], outcomes: list[Delivery]) -> None:
    """Record what became of each push, while its alert is still "sending",
    CLAIM_CHUNK to a transaction. An alert that ends loses its look angles; one
    to be sent again keeps them, unless its account moved during the send: then
    it is waiting, with none."""
    counts: Counter[str] = Counter()
    ts = now.timestamp()
    async for chunk in _chunks(list(zip(claimed, outcomes, strict=True))):
        async with async_session_maker() as session, session.begin():
            for alert, outcome in chunk:
                values: dict[str, Any] = {"status": _FAILED, **_NO_LOOK}
                if outcome is Delivery.ACCEPTED:
                    values = {"status": _SENT, "sent_at": now, **_NO_LOOK}
                elif outcome is Delivery.UNKNOWN:
                    values = {"status": _UNKNOWN, **_NO_LOOK}
                elif outcome is Delivery.RETRY and alert.attempts < MAX_SENDS and ts < alert.last_t:
                    values = {"status": _PENDING}
                counts[values["status"]] += 1
                await session.execute(
                    update(AnomalyAlert)
                    .where(AnomalyAlert.id == alert.id, AnomalyAlert.status == _SENDING)
                    .values(**values)
                )
    logger.info(
        "Sent %d anomaly alerts: %d accepted, %d unknown, %d to send again, %d failed",
        len(claimed),
        counts[_SENT],
        counts[_UNKNOWN],
        counts[_PENDING],
        counts[_FAILED],
    )
