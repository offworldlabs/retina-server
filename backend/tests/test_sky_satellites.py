"""Satellites for the app's sky view, and the stored provider answers behind them."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from clients import celestrak
from core.provider_snapshots import ProviderSnapshot
from core.users import _set_sqlite_pragmas
from routes import sky_objects as route
from services import provider_snapshots, sky_satellites
from tests.owner_helpers import as_user, real_sessions, sign_in


def _engine_on(path: Path) -> AsyncEngine:
    """An engine of its own on `path`, with the server's pragmas (WAL, busy timeout),
    so its connections share nothing with another engine's but the file."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    event.listen(engine.sync_engine, "connect", _set_sqlite_pragmas)
    return engine


async def test_only_one_process_wins_the_fetch_lease(tmp_path):
    """Two engines stand in for two server processes: only SQLite's locks on the file order them."""
    engines = [_engine_on(tmp_path / "snapshots.db") for _ in range(2)]
    try:
        async with engines[0].begin() as conn:
            await conn.run_sync(ProviderSnapshot.__table__.create)
        makers = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
        now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

        taken = await asyncio.gather(
            *(provider_snapshots.try_lease("celestrak:visual", now, 600, maker=makers[i % 2]) for i in range(8))
        )

        assert sorted(t is not None for t in taken) == [False] * 7 + [True]
        snapshot = await provider_snapshots.read("celestrak:visual", maker=makers[1])
        assert snapshot is not None
        assert snapshot.lease_until == datetime(2026, 12, 11, 12, 10, tzinfo=UTC)
    finally:
        for engine in engines:
            await engine.dispose()


async def test_a_holder_whose_lapsed_lease_was_taken_over_records_nothing(tmp_path):
    """A paused process wakes after another took its lapsed lease and recorded a success."""
    engines = [_engine_on(tmp_path / "snapshots.db") for _ in range(2)]
    try:
        async with engines[0].begin() as conn:
            await conn.run_sync(ProviderSnapshot.__table__.create)
        a, b = (async_sessionmaker(engine, expire_on_commit=False) for engine in engines)
        a_at = datetime(2026, 12, 11, 8, 36, 3, tzinfo=UTC)
        a_token = await provider_snapshots.try_lease("celestrak:visual", a_at, 900, maker=a)
        b_at = a_at + timedelta(minutes=16)
        b_token = await provider_snapshots.try_lease("celestrak:visual", b_at, 900, maker=b)
        assert a_token is not None and b_token is not None
        b_next = datetime(2026, 12, 11, 10, 53, 3, tzinfo=UTC)
        assert await provider_snapshots.record_success(
            "celestrak:visual", b"B's copy", b_at, b_next, lease_until=b_token, maker=b
        )

        a_next = datetime(2026, 12, 11, 9, 8, 3, tzinfo=UTC)
        assert not await provider_snapshots.record_failure(
            "celestrak:visual", 503, a_next, lease_until=a_token, maker=a
        )

        row = await provider_snapshots.read("celestrak:visual", maker=a)
        assert row is not None
        assert (row.next_fetch_at, row.last_status, row.body) == (b_next, 200, b"B's copy")
    finally:
        for engine in engines:
            await engine.dispose()


async def test_a_success_whose_lease_was_taken_over_keeps_its_copy_and_window(tmp_path):
    """A paused process's download counted though another took its lapsed lease, which then
    fails: the copy stays, and the new holder's 15-minute wait does not cut the 2-hour window."""
    engines = [_engine_on(tmp_path / "snapshots.db") for _ in range(2)]
    try:
        async with engines[0].begin() as conn:
            await conn.run_sync(ProviderSnapshot.__table__.create)
        a, b = (async_sessionmaker(engine, expire_on_commit=False) for engine in engines)
        a_token = await provider_snapshots.try_lease(
            "celestrak:visual", datetime(2026, 12, 11, 8, 36, 3, tzinfo=UTC), 900, maker=a
        )
        b_token = await provider_snapshots.try_lease(
            "celestrak:visual", datetime(2026, 12, 11, 8, 52, 3, tzinfo=UTC), 900, maker=b
        )
        assert a_token is not None and b_token is not None
        a_fetched, a_next = datetime(2026, 12, 11, 8, 37, 3, tzinfo=UTC), datetime(2026, 12, 11, 10, 38, 3, tzinfo=UTC)

        assert not await provider_snapshots.record_success(
            "celestrak:visual", b"A's copy", a_fetched, a_next, lease_until=a_token, maker=a
        )
        row = await provider_snapshots.read("celestrak:visual", maker=b)
        assert row is not None
        assert (row.body, row.fetched_at, row.next_fetch_at) == (b"A's copy", a_fetched, a_next)

        b_next = datetime(2026, 12, 11, 9, 7, 3, tzinfo=UTC)
        assert await provider_snapshots.record_failure("celestrak:visual", 503, b_next, lease_until=b_token, maker=b)
        row = await provider_snapshots.read("celestrak:visual", maker=a)
        assert row is not None
        assert (row.next_fetch_at, row.last_status, row.body) == (a_next, 503, b"A's copy")
    finally:
        for engine in engines:
            await engine.dispose()


async def test_a_lease_of_zero_or_negative_seconds_is_refused_and_writes_nothing(tmp_path):
    """Such a lease would be born lapsed: a second process could take the key at once."""
    engine = _engine_on(tmp_path / "snapshots.db")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(ProviderSnapshot.__table__.create)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        for lease_s in (0, -1):
            with pytest.raises(ValueError):
                await provider_snapshots.try_lease("ll2:upcoming", _T0, lease_s, maker=maker)
        assert await provider_snapshots.read("ll2:upcoming", maker=maker) is None
    finally:
        await engine.dispose()


URL = "/api/auth/me/sky/satellites"
_T0 = datetime(2026, 12, 11, 8, 36, 3, tzinfo=UTC)
# CelesTrak's header and three rows of its GROUP=visual answer of 2026-12-11, then a
# made-up row whose EPOCH has a month 13.
_CSV = (
    b"OBJECT_NAME,OBJECT_ID,EPOCH,MEAN_MOTION,ECCENTRICITY,INCLINATION,RA_OF_ASC_NODE,ARG_OF_PERICENTER,"
    b"MEAN_ANOMALY,EPHEMERIS_TYPE,CLASSIFICATION_TYPE,NORAD_CAT_ID,ELEMENT_SET_NO,REV_AT_EPOCH,BSTAR,"
    b"MEAN_MOTION_DOT,MEAN_MOTION_DDOT\n"
    b"ISS (ZARYA),1998-067A,2026-12-10T20:56:53.891808,15.49825926,.0007214,51.6304,145.6523,116.1012,"
    b"244.0720,0,U,25544,999,59914,.14332E-3,.7686E-4,0\n"
    b"HST,1990-037B,2026-12-11T04:12:33.810048,15.32591130,.0001858,28.4747,309.2648,319.1779,40.8678,0,U,"
    b"20580,999,81573,.18306E-3,.617E-4,0\n"
    b"CSS (TIANHE),2021-035A,2026-12-11T03:06:53.519904,15.60270125,.0007024,41.4709,326.6399,46.2978,"
    b"313.8441,0,U,48274,999,32080,.22194E-3,.18374E-3,0\n"
    b"MADE-UP SAT,2099-001A,2026-13-01T00:00:00,15.5,.001,51.6,1.0,2.0,3.0,0,U,99999,999,1,.1E-3,.1E-4,0\n"
)
_OFF = {"available": False, "stale": False, "fetched_at": None, "source": "CelesTrak", "satellites": []}


class _Upstream:
    """CelesTrak stand-in: counts requests, answers with `reply`, holds them while `gate` is shut."""

    def __init__(self):
        self.calls, self.gate = 0, None
        self.reply = lambda: httpx.Response(200, content=_CSV)

    async def __call__(self, request):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        return self.reply()


@pytest.fixture
async def world(tmp_path, monkeypatch):
    """The flag on, a clock at _T0, a snapshot store on a file of the test's own, a counted upstream."""
    engine = _engine_on(tmp_path / "snapshots.db")
    async with engine.begin() as conn:
        await conn.run_sync(ProviderSnapshot.__table__.create)
    w = SimpleNamespace(up=_Upstream(), now=_T0)
    monkeypatch.setenv("SKY_SATELLITES_ENABLED", "1")
    monkeypatch.setattr(sky_satellites, "_clock", lambda: w.now)
    monkeypatch.setattr(sky_satellites, "_maker", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(celestrak, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(w.up)))
    await celestrak.aclose()
    sky_satellites.reset()
    yield w
    await sky_satellites.aclose()
    sky_satellites.reset()
    await engine.dispose()


async def _settled():
    """Wait for every task but this one: the refreshes requests started in the background."""
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))


async def _ask(world, since_t0=timedelta(0)):
    """One request at _T0 + `since_t0`, answered once the refresh it started, if any, is over."""
    world.now = _T0 + since_t0
    answer = await sky_satellites.satellites()
    await _settled()
    return answer


async def _calls_over(world, reply, wait):
    """Upstream calls after a first fetch answered by `reply`, after a request a second before
    `wait` has passed, and after one at `wait`."""
    world.up.reply = reply
    calls = []
    for since_t0 in (timedelta(0), wait - timedelta(seconds=1), wait):
        assert (await _ask(world, since_t0)).available is False
        calls.append(world.up.calls)
    return calls


async def test_a_second_request_inside_the_window_is_answered_from_the_stored_copy(world):
    await _ask(world)
    answer = await _ask(world, timedelta(hours=2, seconds=59))
    assert (answer.available, answer.fetched_at, len(answer.satellites)) == (True, "2026-12-11T08:36:03Z", 3)
    assert world.up.calls == 1


async def test_a_restart_inside_the_window_fetches_nothing(world):
    await _ask(world)
    sky_satellites.reset()  # a new process: nothing in memory, the same database
    answer = await _ask(world, timedelta(hours=1))
    assert (answer.available, len(answer.satellites)) == (True, 3)
    assert world.up.calls == 1


async def test_after_a_403_nothing_is_fetched_for_2_hours(world):
    assert await _calls_over(world, lambda: httpx.Response(403), timedelta(hours=2)) == [1, 1, 2]


async def test_after_a_503_nothing_is_fetched_for_15_minutes(world):
    assert await _calls_over(world, lambda: httpx.Response(503), timedelta(minutes=15)) == [1, 1, 2]


async def test_after_a_timeout_nothing_is_fetched_for_15_minutes(world):
    def no_answer():
        raise httpx.ReadTimeout("no answer")

    assert await _calls_over(world, no_answer, timedelta(minutes=15)) == [1, 1, 2]


async def test_a_due_copy_is_served_at_once_while_one_refresh_runs(world):
    await _ask(world)
    world.now = _T0 + timedelta(hours=2, seconds=60)
    world.up.gate = asyncio.Event()
    answers = await asyncio.wait_for(asyncio.gather(*(sky_satellites.satellites() for _ in range(5))), 2)
    assert [a.fetched_at for a in answers] == ["2026-12-11T08:36:03Z"] * 5
    world.up.gate.set()
    await _settled()
    assert world.up.calls == 2
    assert (await _ask(world, timedelta(hours=2, seconds=60))).fetched_at == "2026-12-11T10:37:03Z"


async def test_a_copy_is_stale_after_4_hours_and_unavailable_after_7_days(world):
    await _ask(world)
    world.up.reply = lambda: httpx.Response(503)
    older = await _ask(world, timedelta(hours=4, seconds=1))
    assert (older.available, older.stale, older.fetched_at) == (True, True, "2026-12-11T08:36:03Z")
    oldest = await _ask(world, timedelta(days=7, seconds=1))
    assert (oldest.available, oldest.fetched_at, oldest.satellites) == (False, None, [])
    assert world.up.calls == 3


async def test_the_first_request_after_a_week_without_requests_waits_for_the_refresh(world):
    await _ask(world)
    answer = await _ask(world, timedelta(days=7, seconds=1))
    assert (answer.available, answer.fetched_at, world.up.calls) == (True, "2026-12-18T08:36:04Z", 2)


@pytest.fixture
def signed_in(world, client, monkeypatch):
    """Ada signed in, the rate cap 6, every counter empty."""
    real_sessions(monkeypatch)
    monkeypatch.setenv(route.RATE_ENV, "6")
    route.limiter.reset()
    as_user(client, sign_in(client, "ada@example.com"))
    return client


def test_the_first_request_waits_for_the_fetch_and_gets_its_element_sets(signed_in, world):
    body = signed_in.get(URL).json()
    assert [s["NORAD_CAT_ID"] for s in body["satellites"]] == [25544, 20580, 48274]
    assert body["satellites"][0] == {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "EPOCH": "2026-12-10T20:56:53.891808",
        "MEAN_MOTION": 15.49825926,
        "ECCENTRICITY": 0.0007214,
        "INCLINATION": 51.6304,
        "RA_OF_ASC_NODE": 145.6523,
        "ARG_OF_PERICENTER": 116.1012,
        "MEAN_ANOMALY": 244.072,
        "EPHEMERIS_TYPE": 0,
        "CLASSIFICATION_TYPE": "U",
        "NORAD_CAT_ID": 25544,
        "ELEMENT_SET_NO": 999,
        "REV_AT_EPOCH": 59914,
        "BSTAR": 0.00014332,
        "MEAN_MOTION_DOT": 7.686e-05,
        "MEAN_MOTION_DDOT": 0.0,
    }
    assert {k: body[k] for k in ("available", "stale", "fetched_at", "source")} == {
        "available": True,
        "stale": False,
        "fetched_at": "2026-12-11T08:36:03Z",
        "source": "CelesTrak",
    }
    assert world.up.calls == 1


def test_flag_off_answers_unavailable_at_no_rate_cost(signed_in, world, monkeypatch):
    monkeypatch.setenv("SKY_SATELLITES_ENABLED", "0")
    assert [signed_in.get(URL).json() for _ in range(7)] == [_OFF] * 7
    assert world.up.calls == 0
    monkeypatch.setenv("SKY_SATELLITES_ENABLED", "1")
    assert signed_in.get(URL).status_code == 200


def test_signed_out_is_401_with_the_flag_on_or_off(signed_in, world, monkeypatch):
    as_user(signed_in, None)
    for flag in ("0", "1"):
        monkeypatch.setenv("SKY_SATELLITES_ENABLED", flag)
        r = signed_in.get(URL)
        assert (r.status_code, r.json()) == (401, {"detail": "Not authenticated"})
    assert world.up.calls == 0


def test_the_seventh_request_in_a_minute_is_429_with_retry_after(signed_in):
    assert [signed_in.get(URL).status_code for _ in range(6)] == [200] * 6
    r = signed_in.get(URL)
    assert (r.status_code, r.json()) == (429, {"detail": "Too many sky requests"})
    assert int(r.headers["Retry-After"]) >= 1


async def test_a_celestrak_url_ending_in_a_bare_question_mark_falls_back_to_the_default(monkeypatch):
    requested = []

    def upstream(request):
        requested.append(str(request.url))
        return httpx.Response(200, content=_CSV)

    monkeypatch.setenv("CELESTRAK_URL", "https://celestrak.org?")
    monkeypatch.setattr(celestrak, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    await celestrak.aclose()
    try:
        assert (await celestrak.fetch_visual()).status == 200
    finally:
        await celestrak.aclose()
    assert requested == ["https://celestrak.org/NORAD/elements/gp.php?GROUP=visual&FORMAT=csv"]
