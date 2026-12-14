"""Records the fleet's day: the day in progress every hour, and each day as it ends.

One entry per node per UTC day into the fleet history file, which the admin
console's Fleet Visualization page reads (services.fleet_history). Every hour the
day in progress is written again from the server's rolling figures, and a
minute past midnight UTC the day that ended is written for the last time. It
reads what the admin routes read and writes that one runtime file: no node,
registry or database row is changed.

When a day is closed its issues are checked too: the ones the server can
judge from its own data are opened, kept or closed in the fleet issues file
(services.fleet_issue_rules).

Off with FLEET_HISTORY_ENABLED=0; the issue check alone with
FLEET_ISSUES_ENABLED=0. Safe to run in more than one process: each
writes the same day from the same sources, and the file is replaced whole.
"""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta

import core.users
from services import fleet_data, fleet_history

logger = logging.getLogger(__name__)

# After a boot, long enough for the analytics to have been published once.
START_DELAY_S = 180.0
# Past midnight, so the day's last minute is in the rolling figures.
AFTER_MIDNIGHT_S = 60.0
RETRY_S = 900.0


def enabled() -> bool:
    return os.environ.get("FLEET_HISTORY_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def issues_enabled() -> bool:
    return os.environ.get("FLEET_ISSUES_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def seconds_until_next(now: datetime) -> float:
    """From `now` to AFTER_MIDNIGHT_S past the next hour UTC, the first of a day
    being the one that closes the day before."""
    now = now.astimezone(UTC)
    hour = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return (hour - now).total_seconds() + AFTER_MIDNIGHT_S


def closes_a_day(now: datetime) -> bool:
    """Whether `now` is in the first hour of a UTC day: the run that records
    the day that just ended."""
    return now.astimezone(UTC).hour == 0


# How long after midnight a boot still records the day that ended. Later than
# this the rolling 24 hours have moved on too far to stand for that day, and
# the day is left without a record: the page shows it as having no data.
CATCH_UP_S = 6 * 3600.0


async def record_ended_day(now: datetime) -> None:
    """Record the UTC day that most lately ended at `now`, over any entry it
    has, with its issues checked first unless that is switched off."""
    async with core.users.async_session_maker() as session:
        day = await fleet_history.record(session, now, check=issues_enabled())
    logger.info("fleet history: recorded %s for %d nodes", day["date"], len(day["nodes"]))


async def record_today(now: datetime) -> None:
    """Record the UTC day in progress at `now`, over the entry the hour before left."""
    async with core.users.async_session_maker() as session:
        day = await fleet_history.record(session, now, now.astimezone(UTC).date().isoformat())
    logger.debug("fleet history: updated %s for %d nodes", day["date"], len(day["nodes"]))


async def catch_up(now: datetime) -> bool:
    """After a boot: record the day that ended if it has no record and it ended
    within CATCH_UP_S. True when it recorded."""
    now = now.astimezone(UTC)
    since_midnight = (now - now.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()
    if since_midnight > CATCH_UP_S:
        return False
    if fleet_history.ended_day(now) in await asyncio.to_thread(fleet_data.recorded_dates):
        return False
    await record_ended_day(now)
    return True


async def run_once(now: datetime, sleep=asyncio.sleep) -> None:
    """One hour's run: close the day that ended when `now` is the first hour of
    a day, then write the day in progress. Neither failing stops the other."""
    at = now
    if closes_a_day(now):
        for attempt in range(3):
            try:
                await record_ended_day(at)
                break
            except Exception:
                logger.exception("fleet history: the day could not be recorded (attempt %d)", attempt + 1)
                await sleep(RETRY_S)
                at = datetime.now(UTC)
    try:
        await record_today(at)
    except Exception:
        logger.exception("fleet history: the day in progress could not be updated")


async def fleet_history_task() -> None:
    """Update the day in progress every hour and close each UTC day as it ends;
    after a boot, the day that ended if it was missed and the day in progress."""
    if not enabled():
        return
    await asyncio.sleep(START_DELAY_S)
    try:
        await catch_up(datetime.now(UTC))
    except Exception:
        logger.exception("fleet history: the day could not be recorded after the boot")
    try:
        await record_today(datetime.now(UTC))
    except Exception:
        logger.exception("fleet history: the day in progress could not be updated after the boot")
    while True:
        await asyncio.sleep(seconds_until_next(datetime.now(UTC)))
        await run_once(datetime.now(UTC))
