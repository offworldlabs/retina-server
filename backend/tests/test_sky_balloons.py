"""Live weather balloons for the app's sky view, from a mirror of the SondeHub feed, and the route that serves them.

The feed is a local stand-in: an MQTT broker on a websocket at 127.0.0.1, whose
address a mocked lookup names. Places and serials are made up.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve
from websockets.typing import Subprotocol

from clients import sondehub
from routes import sky_objects as route
from services import sky_balloons
from tests.owner_helpers import as_user, real_sessions, sign_in

_T0 = datetime(2026, 12, 11, 12, 40, tzinfo=UTC)
_PLACE = (46.5, 7.25)  # made-up


def _publish(telemetry: list[dict]) -> bytes:
    """An MQTT PUBLISH on `batch` at QoS 0 carrying `telemetry` as JSON."""
    body = b"\x00\x05batch" + json.dumps(telemetry).encode()
    length, header = len(body), bytearray([0x30])
    while True:
        byte, length = length & 0x7F, length >> 7
        header.append(byte | (0x80 if length else 0))
        if not length:
            return bytes(header) + body


class _Broker:
    """Answers CONNECT and SUBSCRIBE (sending `before_suback` first, as MQTT 3.1.1 allows), then
    sends what is put in `outbox`, one websocket message each."""

    def __init__(self) -> None:
        self.connections = 0
        self.received: list[bytes] = []
        self.closed = asyncio.Event()
        self.before_suback: list[bytes] = []
        self.outbox: asyncio.Queue[bytes] = asyncio.Queue()

    async def handler(self, ws: ServerConnection) -> None:
        self.connections += 1
        self.received.append(await ws.recv(decode=False))
        await ws.send(b"\x20\x02\x00\x00")
        self.received.append(await ws.recv(decode=False))
        for packet in self.before_suback:
            await ws.send(packet)
        await ws.send(b"\x90\x03\x00\x01\x00")

        async def push() -> None:
            while True:
                await ws.send(await self.outbox.get())

        pusher = asyncio.create_task(push())
        try:
            async for message in ws:
                self.received.append(bytes(message) if isinstance(message, bytes) else message.encode())
        finally:
            pusher.cancel()
            self.closed.set()


@pytest.fixture
async def feed(monkeypatch):
    """The flag on, a clock at _T0, a counted lookup naming the local broker."""
    broker = _Broker()
    async with serve(broker.handler, "127.0.0.1", 0, subprotocols=[Subprotocol("mqtt")]) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        w = SimpleNamespace(broker=broker, lookups=0, now=_T0)
        w.reply = lambda: httpx.Response(200, text=f"ws://127.0.0.1:{port}/")

        def lookup(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/sondes/websocket"
            w.lookups += 1
            return w.reply()

        monkeypatch.setenv("SKY_BALLOONS_ENABLED", "1")
        monkeypatch.setenv("SONDEHUB_URL", "http://sondehub.test")
        monkeypatch.setattr(sky_balloons, "_clock", lambda: w.now)
        monkeypatch.setattr(sondehub, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(lookup)))
        await sondehub.aclose()
        sky_balloons.reset()
        yield w
        await sky_balloons.aclose()


def _sonde(serial: str, at: str, lat: float, lon: float, **more) -> dict:
    return {"serial": serial, "datetime": at, "lat": lat, "lon": lon, **more}


async def test_live_balloons_in_range_come_nearest_first_without_uploader_fields(feed):
    uploader = {"uploader_callsign": "MADE-UP-1", "uploader_position": "46.4,7.2", "uploader_antenna": "dipole"}
    batch = [
        _sonde("Z1000001", "2026-12-11T12:39:40Z", 46.7, 7.25, alt=1000.0, type="RS41", **uploader),
        _sonde("Z1000002", "2026-12-11T12:39:55.5Z", 46.5, 7.5, alt=900, vel_v=-6.1, heading="271", type=7),
        _sonde("Z1000003", "2026-12-11T12:00:00Z", 46.5, 7.26, alt=500.0, type="RS41"),  # 40 min old
        _sonde("Z1000004", "2026-12-11T12:39:50Z", 50.5, 7.25, alt=500.0, type="RS41"),  # 445 km away
        _sonde(
            "Z1000001",
            "2026-12-11T12:39:50Z",
            46.6,
            7.25,
            alt=12345.6,
            vel_v=5.2,
            vel_h=8.4,
            heading=271.0,
            type="RS41",
            uploader_alt=400,
            **uploader,
        ),
    ]
    packet = _publish(batch)
    feed.broker.outbox.put_nowait(packet[:40])
    feed.broker.outbox.put_nowait(packet[40:])

    answer = await sky_balloons.balloons_near(*_PLACE)

    assert answer.model_dump() == {
        "available": True,
        "stale": True,
        "fetched_at": "2026-12-11T12:40:00Z",
        "attribution": "Radiosonde data from SondeHub, CC BY-SA 2.0",
        "balloons": [
            {
                "serial": "Z1000001",
                "type": "RS41",
                "lat": 46.6,
                "lon": 7.25,
                "alt_m": 12345.6,
                "vel_v_ms": 5.2,
                "vel_h_ms": 8.4,
                "heading_deg": 271.0,
                "time": "2026-12-11T12:39:50Z",
            },
            {
                "serial": "Z1000002",
                "type": None,
                "lat": 46.5,
                "lon": 7.5,
                "alt_m": 900.0,
                "vel_v_ms": -6.1,
                "vel_h_ms": None,
                "heading_deg": None,
                "time": "2026-12-11T12:39:55Z",
            },
        ],
    }
    assert "uploader" not in answer.model_dump_json() and "MADE-UP" not in answer.model_dump_json()


async def test_one_feed_serves_every_ask_and_closes_once_nobody_asks(feed):
    feed.broker.outbox.put_nowait(_publish([_sonde("Z2000001", "2026-12-11T12:39:58Z", 46.6, 7.3, alt=3000.0)]))
    first = await sky_balloons.balloons_near(*_PLACE)
    second = await sky_balloons.balloons_near(*_PLACE)
    assert [b.serial for b in first.balloons] == [b.serial for b in second.balloons] == ["Z2000001"]
    assert (feed.lookups, feed.broker.connections) == (1, 1)

    feed.now = _T0 + timedelta(seconds=601)
    feed.broker.outbox.put_nowait(_publish([_sonde("Z2000001", "2026-12-11T12:49:59Z", 46.7, 7.3, alt=9000.0)]))
    await asyncio.wait_for(feed.broker.closed.wait(), 5)

    assert feed.broker.received[-1] == b"\xe0\x00"  # DISCONNECT
    assert (feed.lookups, feed.broker.connections) == (1, 1)


async def test_a_batch_sent_before_the_suback_is_served_and_the_feed_carries_on(feed):
    feed.broker.before_suback.append(_publish([_sonde("Z4000001", "2026-12-11T12:39:58Z", 46.6, 7.3, alt=3000.0)]))
    answer = await sky_balloons.balloons_near(*_PLACE)
    assert (answer.available, [b.serial for b in answer.balloons]) == (True, ["Z4000001"])

    feed.now = _T0 + timedelta(seconds=601)
    feed.broker.outbox.put_nowait(_publish([_sonde("Z4000001", "2026-12-11T12:49:59Z", 46.7, 7.3, alt=9000.0)]))
    await asyncio.wait_for(feed.broker.closed.wait(), 5)
    # Closed for being idle, with a DISCONNECT: the connection never failed.
    assert (feed.broker.received[-1], feed.lookups, feed.broker.connections) == (b"\xe0\x00", 1, 1)


async def test_a_provider_down_is_retried_only_after_the_backoff(feed, caplog):
    caplog.set_level(logging.INFO)
    caplog.set_level(logging.WARNING, logger="httpx")  # as main.py quiets it
    feed.reply = lambda: httpx.Response(503)

    answer = await asyncio.wait_for(sky_balloons.balloons_near(*_PLACE), 2)
    assert (answer.available, answer.balloons, feed.lookups) == (False, [], 1)

    feed.now = _T0 + timedelta(seconds=10)
    assert (await sky_balloons.balloons_near(*_PLACE)).available is False
    assert feed.lookups == 1

    def refused() -> httpx.Response:
        raise httpx.ConnectError("refused by sondehub.test")

    feed.reply = refused
    feed.now = _T0 + timedelta(seconds=30)
    assert (await asyncio.wait_for(sky_balloons.balloons_near(*_PLACE), 2)).available is False
    assert feed.lookups == 2

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "SondeHub feed failed at lookup: status 503" in text
    for leak in ("sondehub.test", "127.0.0.1", "http", "46.5", "7.25", "refused by"):
        assert leak not in text


async def test_the_first_ask_after_a_failed_feed_and_a_quiet_half_hour_waits_for_the_new_connection(feed):
    # A remaining length over four bytes ends the first connection right after its one batch.
    batch = _publish([_sonde("Z5000001", "2026-12-11T12:39:58Z", 46.6, 7.3, alt=3000.0)])
    feed.broker.outbox.put_nowait(batch + b"\x30\xff\xff\xff\xff\x01")
    ask = asyncio.ensure_future(sky_balloons.balloons_near(*_PLACE))
    await asyncio.sleep(0)  # the ask has started the first connection
    first_connection = sky_balloons._task
    assert first_connection is not None
    assert [b.serial for b in (await ask).balloons] == ["Z5000001"]
    # Both ends of the first connection have closed, so the next batch goes to the second.
    await asyncio.wait_for(first_connection, 5)
    await asyncio.wait_for(feed.broker.closed.wait(), 5)

    feed.now = _T0 + timedelta(minutes=31)
    waiting = asyncio.ensure_future(sky_balloons.balloons_near(*_PLACE))
    await asyncio.sleep(0)  # the ask has started the second connection, which stays silent for now
    # 11 s after that connection started its first wait is over: a new ask answers at once, and only it.
    feed.now = _T0 + timedelta(minutes=31, seconds=11)
    meanwhile = await asyncio.wait_for(sky_balloons.balloons_near(*_PLACE), 1)
    assert (meanwhile.available, meanwhile.balloons, waiting.done()) == (False, [], False)

    feed.broker.outbox.put_nowait(_publish([_sonde("Z5000002", "2026-12-11T13:10:58Z", 46.6, 7.3, alt=4000.0)]))
    answer = await asyncio.wait_for(waiting, 5)
    assert (answer.available, answer.fetched_at, feed.broker.connections) == (True, "2026-12-11T13:11:11Z", 2)
    assert [b.serial for b in answer.balloons] == ["Z5000002"]


URL = "/api/auth/me/sky/balloons"
POS = {"lat": 46.5, "lon": 7.25}  # made-up
BALLOON = {
    "serial": "Z3000001",
    "type": "RS41",
    "lat": 46.6,
    "lon": 7.25,
    "alt_m": 12345.6,
    "vel_v_ms": 5.2,
    "vel_h_ms": 8.4,
    "heading_deg": 271.0,
    "time": "2026-12-11T12:39:50Z",
}
LIVE = {
    "available": True,
    "stale": False,
    "fetched_at": "2026-12-11T12:40:00Z",
    "attribution": "Radiosonde data from SondeHub, CC BY-SA 2.0",
    "balloons": [BALLOON],
}
OFF = {**LIVE, "available": False, "fetched_at": None, "balloons": []}


@pytest.fixture
def sky(client, monkeypatch):
    """Ada signed in, the flag on, the rate cap 6, a feed that records what it is asked."""
    real_sessions(monkeypatch)
    calls = []

    async def near(lat, lon):
        calls.append((lat, lon))
        return sky_balloons.SkyBalloonsAnswer.model_validate(LIVE)

    monkeypatch.setattr(sky_balloons, "enabled", lambda: True)
    monkeypatch.setattr(sky_balloons, "balloons_near", near)
    monkeypatch.setenv(route.RATE_ENV, "6")
    route.limiter.reset()
    as_user(client, sign_in(client, "ada@example.com"))
    return client, calls


def test_no_session_is_401_before_the_flag_the_body_or_the_feed(sky, monkeypatch):
    client, calls = sky
    as_user(client, None)
    for flag in (False, True):
        monkeypatch.setattr(sky_balloons, "enabled", lambda flag=flag: flag)
        r = client.post(URL, json={"lat": "not a number"})
        assert (r.status_code, r.json()) == (401, {"detail": "Not authenticated"})
    assert calls == []


def test_flag_off_answers_unavailable_without_the_feed_or_the_rate(sky, monkeypatch):
    client, calls = sky
    monkeypatch.setattr(sky_balloons, "enabled", lambda: False)
    assert [client.post(URL, content=b"not json").json() for _ in range(8)] == [OFF] * 8
    assert calls == []


def test_flag_on_answers_the_feed(sky):
    client, calls = sky
    assert client.post(URL, json=POS).json() == LIVE
    assert calls == [(46.5, 7.25)]


def test_a_bad_body_is_422_naming_the_field_never_the_value(sky):
    client, calls = sky
    r = client.post(URL, json={"lat": 91.4321, "lon": 7.25})
    assert (r.status_code, [e["loc"] for e in r.json()["detail"]]) == (422, [["body", "lat"]])
    assert not any(s in r.text for s in ("91.4321", "7.25", "input"))
    assert calls == []


def test_the_seventh_request_in_a_minute_is_429_for_that_account_only(sky):
    client, _ = sky
    assert [client.post(URL, json=POS).status_code for _ in range(6)] == [200] * 6
    r = client.post(URL, json=POS)
    assert (r.status_code, r.json()) == (429, {"detail": "Too many sky requests"})
    assert int(r.headers["Retry-After"]) >= 1
    as_user(client, sign_in(client, "bob@example.com"))
    assert client.post(URL, json=POS).status_code == 200


def test_no_log_record_holds_a_coordinate_even_when_the_feed_fails(sky, monkeypatch, caplog):
    client, _ = sky
    caplog.set_level("DEBUG")

    async def failing(lat, lon):
        raise RuntimeError(f"upstream refused {lat} {lon} at /v2/point/{lat}/{lon}/90")

    monkeypatch.setattr(sky_balloons, "balloons_near", failing)
    r = client.post(URL, json=POS)
    assert (r.status_code, r.json()) == (200, OFF)
    seen = caplog.text + str([rec.args for rec in caplog.records])
    assert "RuntimeError" in seen
    assert not any(c in seen for c in ("46.5", "7.25"))
