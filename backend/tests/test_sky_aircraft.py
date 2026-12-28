"""The per-cell aircraft cache: one fetch per cell, stale then unavailable, nothing about the observer kept."""

import asyncio
import gc
import logging
from types import SimpleNamespace

import httpx
import pytest

from clients import adsb_service
from config import constants
from services import adsb_budget, sky_aircraft
from services.adsb_budget import AdsbBudget

_NOW_MS = 1_790_000_000_000
# Open ocean.  _HERE's cell is centred on 0.157, -140.175 and fetched with a 74 nm radius.
_HERE, _NEAR, _FAR = (0.15, -140.2), (0.17, -140.17), (10.0, -140.0)


def _too_many():
    return httpx.Response(429, headers={"Retry-After": "30"})


def _ac(hex_, lat, lon, alt, **over):
    row = {"hex": hex_, "flight": "", "lat": lat, "lon": lon, "alt_baro": alt, "gs": 450, "track": 270.0}
    return {**row, "seen_pos": 4.0, **over}


class _Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class _Upstream:
    """adsb-service stand-in: counts requests, answers with ``reply``, holds them while ``gate`` is shut."""

    def __init__(self):
        self.paths, self.gate = [], None
        self.reply = lambda: httpx.Response(200, json={"now": _NOW_MS, "ac": [_ac("a00001", *_HERE, 35000)]})

    async def __call__(self, request):
        self.paths.append(request.url.path)
        if self.gate is not None:
            await self.gate.wait()
        return self.reply()


@pytest.fixture(autouse=True)
async def world(monkeypatch):
    clock, up, builds = _Clock(), _Upstream(), []

    def client(**kwargs):
        builds.append(1)
        return adsb_service.AdsbServiceClient(transport=httpx.MockTransport(up), **kwargs)

    monkeypatch.setenv("SKY_AIRCRAFT_ENABLED", "1")
    for name, value in (("RANGE_KM", "100"), ("REFRESH_S", "5"), ("STALE_MAX_S", "60")):
        monkeypatch.setenv(f"SKY_AIRCRAFT_{name}", value)
    monkeypatch.setattr(constants, "_warned_bounded_env", set())
    monkeypatch.setattr(constants, "SKY_MAX_CELLS", 128)
    monkeypatch.setattr(sky_aircraft, "_clock", clock)
    monkeypatch.setattr(sky_aircraft, "_wall", lambda: _NOW_MS / 1000 + 10)
    monkeypatch.setattr(sky_aircraft, "AdsbServiceClient", client)
    # The client dates rows from its own receipt time; the budgets run on the fake clock and never pace here.
    monkeypatch.setattr(adsb_service, "time", SimpleNamespace(time=lambda: _NOW_MS / 1000))
    monkeypatch.setattr(adsb_budget, "shared", AdsbBudget(rate_per_s=1000, burst=1000, clock=clock))
    monkeypatch.setattr(sky_aircraft, "_cold", AdsbBudget(rate_per_s=1000, burst=1000, max_wait_s=0.0, clock=clock))
    sky_aircraft.reset()
    yield SimpleNamespace(clock=clock, up=up, builds=builds)
    await sky_aircraft.aclose()
    sky_aircraft.reset()


async def test_fifty_requests_on_a_cold_cell_make_one_fetch(world):
    answers = await asyncio.gather(*[sky_aircraft.aircraft_near(*_HERE) for _ in range(50)])
    assert len(world.up.paths) == 1
    assert [a.available for a in answers] == [True] * 50


async def test_a_cell_is_fetched_once_per_refresh_whoever_asks(world):
    near = sky_aircraft.aircraft_near
    await near(*_HERE)
    await near(*_NEAR)
    await near(*_FAR)
    world.clock.now += 5
    await near(*_NEAR)
    cell_a, cell_b = "/v2/point/0.157/-140.175/74", "/v2/point/10.0495/-140.0254/74"
    assert world.up.paths == [cell_a, cell_b, cell_a]


async def test_the_answer_lists_what_is_above_the_horizon_nearest_first(world):
    world.up.reply = lambda: httpx.Response(
        200,
        json={
            "now": _NOW_MS,
            "ac": [
                _ac("a00003", 0.15, -139.6, 38000, seen_pos=10.0, gs=400, track=90.0),
                _ac("a00002", 0.35, -140.0, 20000, flight="DAL123 ", r="N123AB", t="B738", baro_rate=1500),
                _ac("a00001", *_HERE, 35000, seen_pos=0.0),
                _ac("a00004", 0.15, -139.4, 1000),  # 89 km away, behind the curve
                _ac("a00005", 0.15, -138.5, 35000),  # 190 km away, past the range
                _ac("a00006", 0.15, -140.0, 0),  # on the ground
            ],
        },
    )
    answer = await sky_aircraft.aircraft_near(*_HERE)
    over, a, b = answer.aircraft
    assert (answer.available, answer.stale, answer.range_km) == (True, False, 100.0)
    assert [x["hex"] for x in answer.aircraft] == ["a00001", "a00002", "a00003"]
    assert over["altitude_m"] == pytest.approx(10668.0)
    assert over["elevation_deg"] == pytest.approx(90.0, abs=1e-6)
    assert over["range_m"] == pytest.approx(10668.0, abs=1e-3)
    assert over["position_age_s"] == 10.0
    assert a == pytest.approx(
        {
            "hex": "a00002",
            "callsign": "DAL123",
            "registration": "N123AB",
            "type": "B738",
            "lat": 0.35,
            "lon": -140.0,
            "altitude_m": 6096.0,
            "ground_speed_ms": 231.4998,
            "track_deg": 270.0,
            "vertical_rate_ms": 7.62,
            "position_age_s": 14.0,
            "azimuth_deg": 45.19157040286777,
            "elevation_deg": 10.846804257352758,
            "range_m": 31981.898726210038,
        }
    )
    assert b["callsign"] is b["registration"] is b["type"] is b["vertical_rate_ms"] is None
    assert (b["position_age_s"], b["ground_speed_ms"], b["track_deg"]) == (20.0, 205.7776, 90.0)
    assert set(b) == set(a)


async def test_a_failed_refresh_serves_the_last_rows_stale_then_nothing(world):
    up, near = world.up, sky_aircraft.aircraft_near
    first = await near(*_HERE)
    assert (first.available, first.stale, first.age_s, len(up.paths)) == (True, False, 0.0, 1)
    up.reply = _too_many
    world.clock.now += 6
    second = await near(*_HERE)
    assert (second.available, second.stale, second.age_s, len(up.paths)) == (True, True, 6.0, 2)
    world.clock.now += 10  # inside the 30 s the upstream asked for
    third = await near(*_HERE)
    assert (third.stale, third.age_s, len(up.paths)) == (True, 16.0, 2)
    assert [x["hex"] for x in third.aircraft] == ["a00001"]
    world.clock.now += 45  # 61 s since the last good answer
    assert await near(*_HERE) == sky_aircraft.off_answer()
    assert len(up.paths) == 3


async def test_a_server_error_is_retried_only_after_the_window(world):
    world.up.reply = lambda: httpx.Response(500)
    assert await sky_aircraft.aircraft_near(*_HERE) == sky_aircraft.off_answer()
    world.clock.now += 2
    await sky_aircraft.aircraft_near(*_HERE)  # inside the 5 s window: no request
    assert len(world.up.paths) == 1
    world.clock.now += 3
    await sky_aircraft.aircraft_near(*_HERE)
    assert len(world.up.paths) == 2


async def test_the_cache_holds_at_most_128_cells(world):
    for i in range(200):
        await sky_aircraft.aircraft_near(-50.0 + i * 0.5, -140.0)
    assert (len(world.up.paths), len(sky_aircraft._cache)) == (200, 128)


async def test_a_cancelled_waiter_does_not_cancel_the_shared_fetch(world):
    world.up.gate = asyncio.Event()
    callers = [asyncio.create_task(sky_aircraft.aircraft_near(*_HERE)) for _ in range(3)]
    async with asyncio.timeout(5):
        while not world.up.paths:
            await asyncio.sleep(0)
    callers[0].cancel()
    world.up.gate.set()
    done = await asyncio.gather(*callers, return_exceptions=True)
    assert isinstance(done[0], asyncio.CancelledError)
    assert [r.available for r in done[1:]] == [True, True]
    assert len(world.up.paths) == 1


async def test_logs_carry_no_position_cell_or_url(world, caplog):
    caplog.set_level(logging.DEBUG)
    await sky_aircraft.aircraft_near(*_HERE)
    for step, reply in ((6, _too_many), (31, lambda: httpx.Response(500))):
        world.up.reply = reply
        world.clock.now += step
        await sky_aircraft.aircraft_near(*_HERE)
    gc.collect()
    assert len(world.up.paths) == 3
    # httpx and httpcore log URLs but main.py holds them at WARNING, so only the modules involved are read.
    mine = [
        r for r in caplog.records if r.name in ("services.sky_aircraft", "clients.adsb_service", "services.adsb_budget")
    ]
    text = "\n".join(logging.Formatter().format(r) for r in mine)
    for banned in ("0.15", "-140.2", "0.157", "-140.175", "/v2/point", "200, 88"):
        assert banned not in text
    # A refresh the budget refuses or a 429 answers is routine under a busy poller and stays at DEBUG; the 429 itself is
    # warned once by the client, other failures warn.
    assert [(r.levelname, r.getMessage()) for r in mine] == [
        ("DEBUG", "aircraft refreshed, 1 aircraft, 1 cells cached"),
        ("WARNING", "adsb-service answered 429, holding every request for 30 s"),
        ("DEBUG", "aircraft refresh failed (RateLimited), 1 cells cached"),
        ("WARNING", "aircraft refresh failed (HTTPStatusError), 1 cells cached"),
    ]
    assert not [r for r in caplog.records if r.name == "asyncio" and "never retrieved" in r.getMessage()]


async def test_only_an_exact_1_turns_the_feature_on_and_off_builds_no_client(world, monkeypatch):
    for value, expected in (("1", True), ("true", False), ("0", False), ("", False)):
        monkeypatch.setenv("SKY_AIRCRAFT_ENABLED", value)
        assert sky_aircraft.enabled() is expected
    monkeypatch.delenv("SKY_AIRCRAFT_ENABLED")
    assert sky_aircraft.enabled() is False
    assert await sky_aircraft.aircraft_near(*_HERE) == sky_aircraft.SkyAnswer(False, False, None, 100.0, [])
    assert (world.builds, world.up.paths) == ([], [])


def test_a_bad_setting_falls_back_with_one_warning_that_does_not_quote_it(monkeypatch, caplog):
    parse = constants.parse_bounded_float_env
    for bad in ("banana-123", "7777"):  # not a number, out of range
        monkeypatch.setenv("SKY_AIRCRAFT_RANGE_KM", bad)
        assert parse("SKY_AIRCRAFT_RANGE_KM", 100.0, 10.0, 300.0) == 100.0
    # Read on every request, it warns once per name.
    assert [r.getMessage() for r in caplog.records] == [
        "SKY_AIRCRAFT_RANGE_KM must be a number from 10 to 300, using 100"
    ]
    caplog.clear()
    monkeypatch.setenv("SKY_AIRCRAFT_RANGE_KM", " ")
    assert parse("SKY_AIRCRAFT_RANGE_KM", 100.0, 10.0, 300.0) == 100.0
    monkeypatch.setenv("SKY_AIRCRAFT_RANGE_KM", "250")
    assert parse("SKY_AIRCRAFT_RANGE_KM", 100.0, 10.0, 300.0) == 250.0
    assert caplog.records == []


async def test_settings_changed_after_import_apply_to_the_next_request(world, monkeypatch):
    monkeypatch.setenv("SKY_AIRCRAFT_RANGE_KM", "150")
    monkeypatch.setenv("SKY_AIRCRAFT_REFRESH_S", "10")
    monkeypatch.setenv("SKY_AIRCRAFT_STALE_MAX_S", "10")
    first = await sky_aircraft.aircraft_near(*_HERE)
    assert (first.range_km, world.up.paths) == (150.0, ["/v2/point/0.157/-140.175/101"])
    world.clock.now += 8  # past the default 5 s, inside the 10 s
    assert (await sky_aircraft.aircraft_near(*_HERE)).age_s == 8.0
    assert len(world.up.paths) == 1
    world.up.reply = _too_many
    world.clock.now += 3  # 11 s old: past the 10 s stale bound, inside the default 60 s
    assert await sky_aircraft.aircraft_near(*_HERE) == sky_aircraft.off_answer()


async def test_an_upstream_that_never_answers_is_given_up_on_at_the_deadline(world, monkeypatch):
    monkeypatch.setattr(constants, "SKY_FETCH_DEADLINE_S", 0.05)
    world.up.gate = asyncio.Event()  # never opened
    async with asyncio.timeout(5):
        assert await sky_aircraft.aircraft_near(*_HERE) == sky_aircraft.off_answer()
    assert len(world.up.paths) == 1
    world.up.gate.set()
    world.clock.now += 5  # the retry window has passed
    assert (await sky_aircraft.aircraft_near(*_HERE)).available
    assert len(world.up.paths) == 2


async def test_a_cell_asked_once_and_abandoned_is_dropped_when_another_is_stored(world):
    await sky_aircraft.aircraft_near(*_HERE)
    world.clock.now += 61  # past the 60 s stale bound
    await sky_aircraft.aircraft_near(*_FAR)
    assert len(sky_aircraft._cache) == 1


async def test_new_cells_beyond_the_cold_burst_are_refused_without_a_request_or_an_entry(world, monkeypatch):
    # Three tokens that never refill, so only the cold budget decides.
    monkeypatch.setattr(sky_aircraft, "_cold", AdsbBudget(rate_per_s=0.5, burst=3, max_wait_s=0.0, clock=lambda: 0.0))
    near = sky_aircraft.aircraft_near
    first = await asyncio.gather(*[near(0.0, -140.0) for _ in range(5)])  # five callers share one token
    others = [await near(lat, -140.0) for lat in (10.0, 20.0, 30.0)]
    assert [a.available for a in first + others] == [True] * 5 + [True, True, False]
    assert (len(world.up.paths), len(sky_aircraft._cache)) == (3, 3)
    world.clock.now += 5
    assert (await near(0.0, -140.0)).available  # a cell with an entry spends no cold token
    assert len(world.up.paths) == 4


async def test_the_sky_never_takes_the_last_three_tokens_the_poller_queues_for(world, monkeypatch):
    bucket = AdsbBudget(rate_per_s=1.0, burst=6, clock=world.clock)
    monkeypatch.setattr(adsb_budget, "shared", bucket)
    for _ in range(3):  # a busy poller leaves 3 of the 6
        await bucket.acquire()
    assert await sky_aircraft.aircraft_near(*_HERE) == sky_aircraft.off_answer()
    assert world.up.paths == []
    poller = adsb_service.AdsbServiceClient(transport=httpx.MockTransport(world.up))
    try:
        await poller.fetch_point(0.0, -140.0, 10)  # the same bucket serves a caller with no reserve
    finally:
        await poller.aclose()
    world.clock.now += 2  # back to 4 tokens
    assert (await sky_aircraft.aircraft_near(*_FAR)).available
    assert len(world.up.paths) == 2


async def test_a_new_cell_the_shared_budget_would_refuse_spends_no_cold_token(world, monkeypatch):
    shared = AdsbBudget(rate_per_s=1.0, burst=6, clock=world.clock)
    monkeypatch.setattr(adsb_budget, "shared", shared)
    # Three tokens that never refill: a token spent on a request that never leaves would show later.
    monkeypatch.setattr(sky_aircraft, "_cold", AdsbBudget(rate_per_s=0.5, burst=3, max_wait_s=0.0, clock=lambda: 0.0))
    for _ in range(3):  # a busy poller leaves the bucket at the reserve
        await shared.acquire()
    cells = [(0.0, -140.0), (10.0, -140.0), (20.0, -140.0)]
    assert [await sky_aircraft.aircraft_near(*c) for c in cells] == [sky_aircraft.off_answer()] * 3
    assert world.up.paths == []
    world.clock.now += 3  # back to 6 tokens
    served = [await sky_aircraft.aircraft_near(*c) for c in cells]
    assert [(a.available, a.age_s) for a in served] == [(True, 0.0)] * 3
    assert len(world.up.paths) == 3


async def test_motion_the_source_lacks_or_that_is_junk_is_null(world):
    plain = _ac("a00001", 0.15, -140.2, 35000, gs=400)

    def lacking(hex_, *keys):
        return {k: v for k, v in {**plain, "hex": hex_}.items() if k not in keys}

    world.up.reply = lambda: httpx.Response(
        200,
        json={
            "now": _NOW_MS,
            "ac": [
                lacking("a00001", "gs", "track"),
                {**plain, "hex": "a00002", "gs": 1e308},
                {**plain, "hex": "a00003", "gs": 400, "track": 400.0},
                {**plain, "hex": "a00004", "gs": 0, "track": 360},
                lacking("a00005", "track"),
                lacking("a00006", "gs"),
            ],
        },
    )
    answer = await sky_aircraft.aircraft_near(*_HERE)
    assert {x["hex"]: (x["ground_speed_ms"], x["track_deg"]) for x in answer.aircraft} == {
        "a00001": (None, None),
        "a00002": (None, 270.0),
        "a00003": (205.7776, None),
        "a00004": (0.0, 0.0),
        "a00005": (205.7776, None),
        "a00006": (None, 270.0),
    }
