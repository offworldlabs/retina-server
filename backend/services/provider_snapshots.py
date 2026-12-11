"""Upstream provider answers, kept one row per provider query, and the lease that
decides which process may fetch a query next.

A provider such as CelesTrak asks to be fetched at most once per update window.
The row's `next_fetch_at` is the end of that window, and the lease is what keeps
two processes, or this one before and after a restart, from both fetching the
same key inside it: taking it is one statement that SQLite runs under its write
lock, so of any number of processes asking at once, one gets it.

A holder records the outcome, which ends its lease. A holder that dies mid-fetch
records nothing, and its lease lapses `lease_s` after it was taken, when the key
can be leased again. So callers pick `lease_s` as the wait they want after a
fetch whose outcome is unknown.

A holder can also outlive its lease without dying: a process paused or suspended
mid-fetch may wake after another one took the lapsed lease, fetched and recorded.
Its outcome would then replace the newer one, and the next-fetch time it brings
can fall inside the window the newer download opened. So records are fenced:
try_lease returns the end of the lease it took, which is that lease's token, and
a record writes as the holder only while the row's lease still ends then. A
holder whose lapsed lease nobody took still records, as its token is still on
the row. A lease is only taken once the one before it has ended or lapsed, so
each ends later than any before it, and no two leases of a key share a token.

A record whose lease was taken over, or has already ended, is told so. A failure
then writes nothing. A success has downloaded all the same, and the provider
counted that download: its answer is kept when the row holds none or an older
one, and the row's next-fetch time moves to the success's when that is later, so
the window the download opened holds. The lease and the last status stay the
current holder's.

While a lease is held, its holder's record only moves the next-fetch time later
too: it keeps the later of the stored time and its own. Its own is normally the
later, since a lease is only taken once the stored time has come; it is the
earlier only after a superseded success opened a longer window, which a shorter
wait after a failure must not cut short.

Every call opens a session of its own and closes it before returning, so none is
held across a fetch. `maker` names the sessions to use, the server's database
when it is left out.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, LargeBinary, case, func, literal, or_, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import core.users
from core.provider_snapshots import ProviderSnapshot
from core.timestamps import UTCDateTime


@dataclass(frozen=True)
class Snapshot:
    """One key's row as stored; core/provider_snapshots.py says what each field means."""

    key: str
    body: bytes | None
    fetched_at: datetime | None
    next_fetch_at: datetime
    last_status: int | None
    lease_until: datetime | None


def _sessions(maker: async_sessionmaker[AsyncSession] | None) -> async_sessionmaker[AsyncSession]:
    # Looked up per call rather than at import, so the database is whichever
    # core.users points at when the call is made.
    return core.users.async_session_maker if maker is None else maker


async def read(key: str, *, maker: async_sessionmaker[AsyncSession] | None = None) -> Snapshot | None:
    """The key's row, or None when nothing was ever leased or recorded under it."""
    async with _sessions(maker)() as session:
        row = await session.get(ProviderSnapshot, key)
        if row is None:
            return None
        return Snapshot(
            key=row.key,
            body=row.body,
            fetched_at=row.fetched_at,
            next_fetch_at=row.next_fetch_at,
            last_status=row.last_status,
            lease_until=row.lease_until,
        )


async def try_lease(
    key: str, now: datetime, lease_s: float, *, maker: async_sessionmaker[AsyncSession] | None = None
) -> datetime | None:
    """Take the key's fetch lease until `now` + `lease_s`, and return that end, the lease's token.

    Taken when the key has no row yet, which is then written due at `now` with
    nothing stored, or when its `next_fetch_at` has come and no lease is live.
    Otherwise None, and the row is left as it was.

    The check and the write are one statement, so no other process can take the
    lease between them. The token is the value as stored, read back by the same
    statement, so a record that hands it back compares equal to the row's.

    Raises ValueError, before touching the database, when `lease_s` is not a
    finite number above 0: such a lease is born lapsed, so another process could
    take the key at once and both would fetch.
    """
    # A lease under half a microsecond rounds to no time at all, so it is born lapsed too.
    if not (math.isfinite(lease_s) and timedelta(seconds=lease_s) > timedelta(0)):
        raise ValueError("lease_s must be a finite number of seconds above 0")
    insert = sqlite_insert(ProviderSnapshot).values(
        key=key, next_fetch_at=now, lease_until=now + timedelta(seconds=lease_s)
    )
    # The comparisons bind `now` as the column's own type, so it is stored-form
    # UTC on both sides of each one.
    stmt = insert.on_conflict_do_update(
        index_elements=[ProviderSnapshot.key],
        set_={"lease_until": insert.excluded.lease_until},
        where=(ProviderSnapshot.next_fetch_at <= now)
        & or_(ProviderSnapshot.lease_until.is_(None), ProviderSnapshot.lease_until <= now),
    ).returning(ProviderSnapshot.lease_until)
    async with _sessions(maker)() as session:
        # A conflict whose WHERE is false changes no row, and RETURNING then gives none.
        token = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
    return token


async def record_success(
    key: str,
    body: bytes,
    fetched_at: datetime,
    next_fetch_at: datetime,
    *,
    lease_until: datetime,
    maker: async_sessionmaker[AsyncSession] | None = None,
) -> bool:
    """Store a fetched answer with status 200, set when the key is due next, and end the lease.

    As the holder only while the key's lease is still the one try_lease returned
    `lease_until` for; says whether it was. When it was not, the answer is still
    kept if the row holds none or one fetched earlier, and `next_fetch_at` still
    moves to the given time if that is later; the lease and the last status are
    left to whoever holds the key now.
    """
    sessions = _sessions(maker)
    if await _write_while_held(
        sessions, key, lease_until, next_fetch_at, body=body, fetched_at=fetched_at, last_status=200
    ):
        return True
    # SQLite evaluates every SET expression against the row as it stood, so
    # `newer` reads the old fetched_at in both, including the one that assigns it.
    newer = or_(ProviderSnapshot.fetched_at.is_(None), ProviderSnapshot.fetched_at < fetched_at)
    stmt = (
        update(ProviderSnapshot)
        .where(ProviderSnapshot.key == key)
        .values(
            body=case((newer, literal(body, LargeBinary())), else_=ProviderSnapshot.body),
            fetched_at=case((newer, literal(fetched_at, UTCDateTime())), else_=ProviderSnapshot.fetched_at),
            next_fetch_at=_later(next_fetch_at),
        )
        .execution_options(synchronize_session=False)
    )
    async with sessions() as session:
        await session.execute(stmt)
        await session.commit()
    return False


async def record_failure(
    key: str,
    status: int | None,
    next_fetch_at: datetime,
    *,
    lease_until: datetime,
    maker: async_sessionmaker[AsyncSession] | None = None,
) -> bool:
    """Record a failed attempt's status (None: no HTTP answer), set when the key is due next,
    and end the lease. The stored answer and its `fetched_at` are kept as they were.

    Only while the key's lease is still the one try_lease returned `lease_until`
    for; says whether it was, and so whether anything was written.
    """
    return await _write_while_held(_sessions(maker), key, lease_until, next_fetch_at, last_status=status)


def _later(next_fetch_at: datetime) -> ColumnElement[datetime]:
    """The later of the row's `next_fetch_at` and the given one, as a SET expression.

    The given time is bound as the column's own type, so both sides are the
    stored text, fixed-width UTC, and SQLite's max() over that text picks the
    later time.
    """
    return func.max(ProviderSnapshot.next_fetch_at, literal(next_fetch_at, UTCDateTime()))


async def _write_while_held(
    sessions: async_sessionmaker[AsyncSession],
    key: str,
    lease_until: datetime,
    next_fetch_at: datetime,
    **values: object,
) -> bool:
    """Write `values` to the key's row, move its `next_fetch_at` to the given one if
    that is later, and end its lease, if the lease still ends at `lease_until`; say
    whether it did.

    The check and the write are one statement, so no lease can be taken between
    them. try_lease always writes the row first, so there is never one to create.
    """
    stmt = (
        update(ProviderSnapshot)
        .where(ProviderSnapshot.key == key, ProviderSnapshot.lease_until == lease_until)
        .values(lease_until=None, next_fetch_at=_later(next_fetch_at), **values)
        .returning(ProviderSnapshot.key)
        .execution_options(synchronize_session=False)
    )
    async with sessions() as session:
        written = (await session.execute(stmt)).first() is not None
        await session.commit()
    return written
