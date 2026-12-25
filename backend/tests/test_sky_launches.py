"""Upcoming rocket launches for the app's sky view, from one Launch Library 2 query kept in the database."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from clients import launch_library
from config import constants
from core.provider_snapshots import ProviderSnapshot
from core.users import _set_sqlite_pragmas
from routes import sky_objects as route
from services import sky_launches
from tests.owner_helpers import as_user, real_sessions, sign_in

# Two results of Launch Library 2's /2.3.0/launches/upcoming/ answer of 2026-12-11T12:45:56Z,
# cut to the keys the parser reads. The second has no mission.
_USSF_321 = {
    "id": "204d06d4-dc38-4551-9f8b-129db30504c5",
    "name": "Falcon 9 Block 5 | USSF-321",
    "net": "2026-12-14T00:11:00Z",
    "net_precision": {"name": "Minute"},
    "window_start": "2026-12-14T00:11:00Z",
    "window_end": "2026-12-14T04:11:00Z",
    "status": {"abbrev": "Go"},
    "pad": {
        "name": "Space Launch Complex 4E",
        "latitude": 34.632,
        "longitude": -120.611,
        "location": {"name": "Vandenberg SFB, CA, USA"},
    },
    "rocket": {"configuration": {"name": "Falcon 9", "full_name": "Falcon 9 Block 5"}},
    "mission": {"orbit": {"name": "Polar Orbit"}},
}
_LEIDOS_5 = {
    "id": "71489c66-8ecd-4610-9847-3620a543fd75",
    "name": "HASTE | Leidos-5",
    "net": "2026-12-31T00:00:00Z",
    "net_precision": {"name": "Year"},
    "window_start": "2026-12-31T00:00:00Z",
    "window_end": "2026-12-31T00:00:00Z",
    "status": {"abbrev": "TBD"},
    "pad": {
        "name": "Rocket Lab Launch Complex 2 (Launch Area 0 C)",
        "latitude": 37.833262,
        "longitude": -75.488235,
        "location": {"name": "Wallops Flight Facility, Virginia, USA"},
    },
    "rocket": {"configuration": {"name": "Electron", "full_name": "Electron"}},
    "mission": None,
}
_T0 = datetime(2026, 12, 11, 12, 45, 56, tzinfo=UTC)


def _body(*results):
    return json.dumps({"results": list(results)}).encode()


class _Upstream:
    """Launch Library 2 stand-in: counts requests, answers with `reply`, holds them while `gate` is shut."""

    def __init__(self):
        self.calls, self.gate = 0, None
        self.reply = lambda: httpx.Response(200, content=_body(_USSF_321, _LEIDOS_5))

    async def __call__(self, request):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        return self.reply()


@pytest.fixture
async def world(tmp_path, monkeypatch):
    """The flag on, a clock at _T0, a snapshot store on a file of the test's own, a counted upstream."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'snapshots.db'}")
    event.listen(engine.sync_engine, "connect", _set_sqlite_pragmas)
    async with engine.begin() as conn:
        await conn.run_sync(ProviderSnapshot.__table__.create)
    w = SimpleNamespace(up=_Upstream(), now=_T0)
    monkeypatch.setenv("SKY_LAUNCHES_ENABLED", "1")
    monkeypatch.setattr(sky_launches, "_clock", lambda: w.now)
    monkeypatch.setattr(sky_launches, "_maker", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(launch_library, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(w.up)))
    await launch_library.aclose()
    sky_launches.reset()
    yield w
    await sky_launches.aclose()
    sky_launches.reset()
    await engine.dispose()


async def _ask(world, since_t0=timedelta(0)):
    """One request at _T0 + `since_t0`, answered once the refresh it started, if any, is over."""
    world.now = _T0 + since_t0
    answer = await sky_launches.launches()
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    return answer


async def _calls_at(world, *asks):
    """Upstream calls counted after each request; with nothing stored, each answer is unavailable."""
    calls = []
    for since_t0 in asks:
        assert (await _ask(world, since_t0)).available is False
        calls.append(world.up.calls)
    return calls


def test_a_real_answer_parses_every_field_and_a_missing_or_unknown_orbit_is_null():
    unknown_orbit = {**_USSF_321, "mission": {"orbit": {"name": "Unknown"}}}
    launches, dropped = launch_library.parse_launches(_body(_USSF_321, _LEIDOS_5, unknown_orbit))
    assert dropped == 0
    assert launches[0].model_dump() == {
        "id": "204d06d4-dc38-4551-9f8b-129db30504c5",
        "name": "Falcon 9 Block 5 | USSF-321",
        "net": "2026-12-14T00:11:00Z",
        "net_precision": "Minute",
        "window_start": "2026-12-14T00:11:00Z",
        "window_end": "2026-12-14T04:11:00Z",
        "status": "Go",
        "pad_name": "Space Launch Complex 4E",
        "pad_lat": 34.632,
        "pad_lon": -120.611,
        "location_name": "Vandenberg SFB, CA, USA",
        "rocket": "Falcon 9 Block 5",
        "mission_orbit": "Polar Orbit",
    }
    assert [(launch.id, launch.rocket, launch.net_precision, launch.mission_orbit) for launch in launches[1:]] == [
        ("71489c66-8ecd-4610-9847-3620a543fd75", "Electron", "Year", None),
        ("204d06d4-dc38-4551-9f8b-129db30504c5", "Falcon 9 Block 5", "Minute", None),
    ]


async def test_a_second_request_and_a_restart_inside_15_minutes_fetch_nothing(world):
    await _ask(world)
    await _ask(world, timedelta(minutes=10))
    sky_launches.reset()  # a new process: nothing in memory, the same database
    answer = await _ask(world, timedelta(minutes=14, seconds=59))
    assert (answer.available, answer.stale, answer.fetched_at) == (True, False, "2026-12-11T12:45:56Z")
    assert [launch.id for launch in answer.launches] == ["204d06d4-dc38-4551-9f8b-129db30504c5"]
    assert world.up.calls == 1


async def test_after_a_429_nothing_is_fetched_before_its_retry_after_nor_before_15_minutes(world):
    world.up.reply = lambda: httpx.Response(429, headers={"Retry-After": "3600"})
    assert await _calls_at(world, timedelta(0), timedelta(minutes=59, seconds=59)) == [1, 1]
    world.up.reply = lambda: httpx.Response(429, headers={"Retry-After": "60"})
    later = (timedelta(hours=1), timedelta(hours=1, minutes=14, seconds=59), timedelta(hours=1, minutes=15))
    assert await _calls_at(world, *later) == [2, 2, 3]


async def test_after_a_503_nothing_is_fetched_for_15_minutes(world):
    world.up.reply = lambda: httpx.Response(503)
    assert await _calls_at(world, timedelta(0), timedelta(minutes=14, seconds=59), timedelta(minutes=15)) == [1, 1, 2]


async def test_only_launches_from_an_hour_ago_to_7_days_ahead_are_answered_in_net_order(world):
    nets = {
        "in-eight-days": "2026-12-19T12:45:56Z",
        "in-six-days": "2026-12-17T12:45:56Z",
        "half-an-hour-ago": "2026-12-11T12:15:56Z",
        "two-hours-ago": "2026-12-11T10:45:56Z",
    }
    body = _body(*({**_USSF_321, "id": launch_id, "net": net} for launch_id, net in nets.items()))
    world.up.reply = lambda: httpx.Response(200, content=body)
    answer = await _ask(world)
    assert [(launch.id, launch.net) for launch in answer.launches] == [
        ("half-an-hour-ago", "2026-12-11T12:15:56Z"),
        ("in-six-days", "2026-12-17T12:45:56Z"),
    ]


async def test_a_200_whose_every_launch_is_dropped_keeps_the_copy_before_it(world):
    await _ask(world)
    unreadable = {**_USSF_321, "pad": {**_USSF_321["pad"], "latitude": "34.632", "longitude": "-120.611"}}
    world.up.reply = lambda: httpx.Response(200, content=_body(unreadable, unreadable))
    await _ask(world, timedelta(minutes=15))
    answer = await _ask(world, timedelta(minutes=16))
    assert (answer.fetched_at, [launch.id for launch in answer.launches], world.up.calls) == (
        "2026-12-11T12:45:56Z",
        ["204d06d4-dc38-4551-9f8b-129db30504c5"],
        2,
    )


async def test_the_first_request_after_a_day_without_requests_waits_for_the_refresh(world):
    await _ask(world)
    answer = await _ask(world, timedelta(hours=25))
    assert (answer.available, answer.fetched_at, world.up.calls) == (True, "2026-12-12T13:45:56Z", 2)


async def test_first_requests_share_one_slow_fetch_and_the_next_request_gets_its_launches(world, monkeypatch):
    monkeypatch.setattr(constants, "SKY_LAUNCHES_FIRST_WAIT_S", 0.05)
    world.up.gate = asyncio.Event()
    answers = await asyncio.wait_for(asyncio.gather(*(sky_launches.launches() for _ in range(5))), 2)
    assert [a.available for a in answers] == [False] * 5
    world.up.gate.set()
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    assert ((await _ask(world)).available, world.up.calls) == (True, 1)


URL = "/api/auth/me/sky/launches"
_LAUNCH = {
    "id": "204d06d4-dc38-4551-9f8b-129db30504c5",
    "name": "Falcon 9 Block 5 | USSF-321",
    "net": "2026-12-14T00:11:00Z",
    "net_precision": "Minute",
    "window_start": "2026-12-14T00:11:00Z",
    "window_end": "2026-12-14T04:11:00Z",
    "status": "Go",
    "pad_name": "Space Launch Complex 4E",
    "pad_lat": 34.632,
    "pad_lon": -120.611,
    "location_name": "Vandenberg SFB, CA, USA",
    "rocket": "Falcon 9 Block 5",
    "mission_orbit": "Polar Orbit",
}
_LIVE = {
    "available": True,
    "stale": False,
    "fetched_at": "2026-12-11T12:45:56Z",
    "source": "Launch Library 2 (The Space Devs)",
    "launches": [_LAUNCH],
}
_OFF = {**_LIVE, "available": False, "fetched_at": None, "launches": []}


@pytest.fixture
def sky(client, monkeypatch):
    """Ada signed in, the flag on, the rate cap 6, an engine that counts its calls."""
    real_sessions(monkeypatch)
    calls = []

    async def launches():
        calls.append(1)
        return sky_launches.SkyLaunchesAnswer.model_validate(_LIVE)

    monkeypatch.setattr(sky_launches, "enabled", lambda: True)
    monkeypatch.setattr(sky_launches, "launches", launches)
    monkeypatch.setenv(route.RATE_ENV, "6")
    route.limiter.reset()
    as_user(client, sign_in(client, "ada@example.com"))
    return client, calls


def test_signed_out_is_401_with_the_flag_on_or_off(sky, monkeypatch):
    client, calls = sky
    as_user(client, None)
    for flag in (False, True):
        monkeypatch.setattr(sky_launches, "enabled", lambda flag=flag: flag)
        r = client.get(URL)
        assert (r.status_code, r.json()) == (401, {"detail": "Not authenticated"})
    assert calls == []


def test_flag_off_answers_unavailable_without_the_engine_or_the_rate(sky, monkeypatch):
    client, calls = sky
    monkeypatch.setattr(sky_launches, "enabled", lambda: False)
    assert [client.get(URL).json() for _ in range(8)] == [_OFF] * 8
    assert calls == []
    monkeypatch.setattr(sky_launches, "enabled", lambda: True)
    assert client.get(URL).status_code == 200


def test_flag_on_answers_the_engine(sky):
    client, calls = sky
    assert client.get(URL).json() == _LIVE
    assert calls == [1]


def test_the_seventh_request_in_a_minute_is_429(sky):
    client, _ = sky
    assert [client.get(URL).status_code for _ in range(6)] == [200] * 6
    r = client.get(URL)
    assert (r.status_code, r.json()) == (429, {"detail": "Too many sky requests"})
    assert int(r.headers["Retry-After"]) >= 1


def test_sources_say_which_sky_sources_are_switched_on(client, monkeypatch):
    real_sessions(monkeypatch)
    as_user(client, sign_in(client, "ada@example.com"))
    monkeypatch.setenv("SKY_SATELLITES_ENABLED", "1")
    monkeypatch.delenv("SKY_BALLOONS_ENABLED", raising=False)
    monkeypatch.setenv("SKY_LAUNCHES_ENABLED", "0")
    r = client.get("/api/auth/me/sky/sources")
    assert (r.status_code, r.json()) == (200, {"satellites": True, "balloons": False, "launches": False})
    as_user(client, None)
    assert client.get("/api/auth/me/sky/sources").status_code == 401
