"""The adsb-service client: point queries, capture times and the rate-limit signal."""

import asyncio
import logging

import httpx
import pytest

from clients import adsb_service
from clients.adsb_service import AdsbServiceClient, RateLimited, parse_point_response
from services import adsb_budget
from services.adsb_budget import AdsbBudget

_NOW_MS = 1_790_000_000_000


@pytest.fixture(autouse=True)
def _fresh_budget():
    # A 429 leaves a penalty on the process-wide budget, which later tests would meet.
    adsb_budget.shared.reset()
    yield
    adsb_budget.shared.reset()


class _FakeTime:
    """A clock whose sleep lets other callers run before it wakes at its deadline."""

    def __init__(self):
        self.now, self.sleeps = 100.0, []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        until = self.now + seconds
        self.sleeps.append(seconds)
        await asyncio.sleep(0)
        self.now = max(self.now, until)


def _budget():
    t = _FakeTime()
    return AdsbBudget(rate_per_s=1.0, burst=2, max_wait_s=2.0, clock=t, sleep=t.sleep), t


async def _refused(budget):
    """The retry_after_s of a refused acquire; None when it passed."""
    try:
        await budget.acquire()
    except RateLimited as exc:
        return exc.retry_after_s


def _row(**over):
    row = {"hex": "A1B2C3", "flight": "DAL123  ", "lat": 34.1, "lon": -84.2, "alt_baro": 35000, "gs": 450.0}
    row.update(track=90.0, seen_pos=4.0)
    row.update(over)
    return row


def test_capture_time_is_the_servers_now_less_seen_pos():
    rows = parse_point_response({"now": _NOW_MS, "ac": [_row(seen_pos=7.5)]}, recv_s=_NOW_MS / 1000 + 0.6)
    assert rows[0]["captured_ms"] == _NOW_MS - 7500


def test_an_answer_is_never_dated_after_its_receipt():
    # A server clock 30 s fast would otherwise hand calibration a fix from our future.
    recv_s = _NOW_MS / 1000
    rows = parse_point_response({"now": _NOW_MS + 30_000, "ac": [_row(seen_pos=1.0)]}, recv_s=recv_s)
    assert rows[0]["captured_ms"] == _NOW_MS - 1000


def test_missing_now_dates_rows_from_receipt():
    rows = parse_point_response({"ac": [_row(seen_pos=3.0)]}, recv_s=_NOW_MS / 1000)
    assert rows[0]["captured_ms"] == _NOW_MS - 3000


def test_a_row_without_seen_pos_is_dropped_rather_than_dated_from_the_poll():
    assert parse_point_response({"now": _NOW_MS, "ac": [_row(seen_pos=None)]}, recv_s=_NOW_MS / 1000) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"lat": None},
        {"lon": float("nan")},
        {"lat": 91.0},
        {"hex": "obj-001"},
        {"hex": ""},
        {"seen_pos": "stale"},
        {"seen_pos": True},
    ],
)
def test_unusable_rows_are_dropped(bad):
    assert parse_point_response({"now": _NOW_MS, "ac": [_row(**bad)]}, recv_s=_NOW_MS / 1000) == []


def test_rows_carry_a_normalised_hex_and_the_feed_fields():
    (row,) = parse_point_response({"now": _NOW_MS, "ac": [_row()]}, recv_s=_NOW_MS / 1000)
    assert row["hex"] == "a1b2c3"
    assert row["flight"] == "DAL123"
    assert (row["lat"], row["lon"], row["alt_baro"], row["gs"], row["track"]) == (34.1, -84.2, 35000, 450.0, 90.0)


@pytest.mark.parametrize("alt", ["ground", 0, -25])
def test_an_aircraft_on_the_ground_is_no_candidate(alt):
    # adsb.lol spells it "ground"; adsb.retina.fm sends a numeric 0.
    assert parse_point_response({"now": _NOW_MS, "ac": [_row(alt_baro=alt)]}, recv_s=_NOW_MS / 1000) == []


@pytest.mark.parametrize("now", [_NOW_MS / 1000, True, _NOW_MS - 3_600_000])
def test_a_now_far_behind_receipt_is_distrusted_and_receipt_used(now):
    # A `now` in seconds, or a bool, would otherwise date every row to 1970.
    rows = parse_point_response({"now": now, "ac": [_row(seen_pos=2.0)]}, recv_s=_NOW_MS / 1000)
    assert rows[0]["captured_ms"] == _NOW_MS - 2000


def test_a_malformed_body_yields_nothing():
    assert parse_point_response({"ac": None}, recv_s=0.0) == []
    assert parse_point_response({"ac": ["not a row"]}, recv_s=0.0) == []


def _client(handler) -> AdsbServiceClient:
    return AdsbServiceClient(transport=httpx.MockTransport(handler))


async def test_fetch_point_asks_the_point_endpoint_and_parses_the_answer():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"now": _NOW_MS, "ac": [_row()]})

    client = _client(handler)
    try:
        rows = await client.fetch_point(34.3634, -83.4981, 144)
    finally:
        await client.aclose()
    assert [r["hex"] for r in rows] == ["a1b2c3"]
    assert seen[0].url == httpx.URL(f"{adsb_service.BASE_URL}/v2/point/34.3634/-83.4981/144")
    assert seen[0].headers["User-Agent"].startswith("retina-server/")


async def test_a_429_raises_rate_limited_carrying_retry_after_and_warns_once(caplog):
    caplog.set_level(logging.DEBUG)
    client = _client(lambda request: httpx.Response(429, headers={"Retry-After": "7"}))
    try:
        with pytest.raises(RateLimited) as exc:
            await client.fetch_point(34.0, -84.0, 100)
        assert exc.value.retry_after_s == 7.0
        # The next request is refused by the local gate before any request goes out, and says nothing.
        with pytest.raises(RateLimited):
            await client.fetch_point(34.0, -84.0, 100)
    finally:
        await client.aclose()
    assert [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "clients.adsb_service"] == [
        ("WARNING", "adsb-service answered 429, holding every request for 7 s")
    ]


async def test_a_429_without_a_usable_retry_after_waits_the_default():
    client = _client(lambda request: httpx.Response(429, headers={"Retry-After": "soon"}))
    try:
        with pytest.raises(RateLimited) as exc:
            await client.fetch_point(34.0, -84.0, 100)
    finally:
        await client.aclose()
    assert exc.value.retry_after_s == adsb_service.DEFAULT_RETRY_AFTER_S


async def test_any_other_error_status_raises():
    client = _client(lambda request: httpx.Response(503))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.fetch_point(34.0, -84.0, 100)
    finally:
        await client.aclose()


async def test_concurrent_callers_take_successive_slots_and_a_far_slot_is_refused():
    budget, t = _budget()
    results = await asyncio.gather(*[_refused(budget) for _ in range(5)])
    assert results == [None, None, None, None, 3.0]
    assert t.sleeps == [1.0, 2.0]
    # The refused caller spent no token: the next slot is 1 s away, not 2.
    assert await _refused(budget) is None
    assert t.sleeps == [1.0, 2.0, 1.0]


async def test_a_penalty_keeps_its_latest_deadline_and_is_capped():
    budget, t = _budget()
    budget.penalize(10)
    budget.penalize(5)
    t.now += 9
    assert await _refused(budget) == 1.0
    t.now += 2
    assert await _refused(budget) is None
    budget.penalize(120)
    t.now += 59
    assert await _refused(budget) == 1.0
    t.now += 2
    assert await _refused(budget) is None


async def test_a_429_to_one_client_holds_back_every_other_client(monkeypatch):
    t = _FakeTime()
    monkeypatch.setattr(adsb_budget, "shared", AdsbBudget(clock=t, sleep=t.sleep))
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"now": _NOW_MS, "ac": [_row()]})

    first = _client(lambda request: httpx.Response(429, headers={"Retry-After": "30"}))
    second = _client(answer)
    try:
        with pytest.raises(RateLimited):
            await first.fetch_point(34.0, -84.0, 100)
        with pytest.raises(RateLimited) as exc:
            await second.fetch_point(34.0, -84.0, 100)
        assert (exc.value.retry_after_s, len(asked)) == (30.0, 0)
        t.now += 31
        assert [r["hex"] for r in await second.fetch_point(34.0, -84.0, 100)] == ["a1b2c3"]
    finally:
        await first.aclose()
        await second.aclose()


async def test_the_service_url_comes_from_the_environment_unless_it_is_unusable(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(200, json={"now": _NOW_MS, "ac": []})

    for value in ("http://adsb-stub.example.com:18431", "ftp://nowhere", "not a url"):
        monkeypatch.setenv("ADSB_SERVICE_URL", value)
        client = _client(handler)
        try:
            await client.fetch_point(34.0, -84.0, 100)
        finally:
            await client.aclose()
    assert hosts == ["adsb-stub.example.com", "adsb.retina.fm", "adsb.retina.fm"]
    assert [r.getMessage() for r in caplog.records] == [
        "ADSB_SERVICE_URL is not a usable http(s) URL, using the default"
    ] * 2


def test_registration_type_and_vertical_rate_ride_along_only_when_usable():
    def parse(**over):
        (row,) = parse_point_response({"now": _NOW_MS, "ac": [_row(**over)]}, recv_s=_NOW_MS / 1000)
        return row

    full = parse(r="N123AB ", t="B738", baro_rate=-640)
    assert (full["registration"], full["type"], full["baro_rate"]) == ("N123AB", "B738", -640)
    for over in ({}, {"r": "", "t": 5, "baro_rate": True}, {"r": " ", "t": None, "baro_rate": "x"}):
        assert {"registration", "type", "baro_rate"}.isdisjoint(parse(**over))
