"""Owner notifications through Expo's push API (services/push_sender.py).

Expo is a stand-in on an httpx.MockTransport, so nothing leaves the machine.
The database is the suite's own, the clock is passed in, and the waits between
attempts are recorded instead of slept.
"""

import asyncio
import json
import logging
import os
import sqlite3
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from core.push import Delivery, PushTicket, PushToken
from core.sessions import open_session
from core.users import User, UserSession, async_session_maker, get_or_create_magic_link_user
from services import push_sender, push_watcher
from services.push_config import PushNote

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
PUSH_URL = "http://127.0.0.1:18426/--/api/v2/push/send"
RECEIPTS_URL = "http://127.0.0.1:18426/--/api/v2/push/getReceipts"
ACCESS_TOKEN = "fake-expo-access-token-not-a-secret"
GONE = {"status": "error", "message": "not registered", "details": {"error": "DeviceNotRegistered"}}


class _Expo:
    """Expo as the sender meets it: the queued answers in turn, then an ok ticket per message."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answers: list[httpx.Response | Callable[[httpx.Request], httpx.Response]] = []
        self.waits: list[float] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else _tickets()
        return answer if isinstance(answer, httpx.Response) else answer(request)

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def sent(self, index: int):
        return json.loads(self.requests[index].content)


@pytest.fixture
def expo(monkeypatch):
    monkeypatch.setenv("PUSH_NOTIFICATIONS_ENABLED", "1")
    monkeypatch.setenv("EXPO_PUSH_URL", PUSH_URL)
    for name in ("EXPO_PUSH_RECEIPTS_URL", "EXPO_ACCESS_TOKEN", "PUSH_RECEIPT_DELAY_S"):
        monkeypatch.delenv(name, raising=False)
    stand_in = _Expo()
    monkeypatch.setattr(push_sender, "_transport", httpx.MockTransport(stand_in.handle))
    monkeypatch.setattr(push_sender, "_sleep", stand_in.sleep)
    return stand_in


def _tickets(errors: dict | None = None):
    """A send's answer: a ticket per message, ok unless `errors` names its token."""

    def answer(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)
        ok = [{"status": "ok", "id": uuid.uuid4().hex} for _ in messages]
        return httpx.Response(200, json={"data": [(errors or {}).get(m["to"], t) for m, t in zip(messages, ok)]})

    return answer


def _token(n: int) -> str:
    return f"ExponentPushToken[{n:03d}abcdefghijklmnopqrs]"


def _note(owner: User) -> PushNote:
    return PushNote(
        str(owner.id),
        "Node ab12cd is offline",
        "RETINA has not heard from it for 2 minutes.",
        {"type": "node_offline", "node_ref": "ab12cd"},
    )


async def _add(*rows) -> None:
    async with async_session_maker() as db:
        async with db.begin():
            db.add_all(rows)


async def _devices(owner: User, *numbers: int, at: datetime = T0) -> list[str]:
    """A token per number, each registered by an app session of its own opened at `at`."""
    for n in numbers:
        _, session = await open_session(owner, user_agent="RETINA/1.0", ip=None, now=at, app=True)
        await _add(
            PushToken(
                token=_token(n),
                user_id=session.user_id,
                session_id=session.id,
                platform="ios",
                created_at=at,
                updated_at=at,
            )
        )
    return [_token(n) for n in numbers]


async def _stored(column) -> list:
    async with async_session_maker() as db:
        return sorted(await db.scalars(select(column)))


async def test_messages_go_100_a_request_and_a_device_expo_no_longer_knows_is_deleted_at_once(expo):
    owner = await get_or_create_magic_link_user("owner@example.com")
    tokens = await _devices(owner, *range(101))
    expo.answers.append(_tickets({_token(7): GONE}))

    assert await push_sender.deliver([_note(owner)], now=T0) == [Delivery.ACCEPTED]

    assert [len(json.loads(request.content)) for request in expo.requests] == [100, 1]
    assert expo.sent(0) + expo.sent(1) == [
        {
            "to": token,
            "title": "Node ab12cd is offline",
            "body": "RETINA has not heard from it for 2 minutes.",
            "data": {"type": "node_offline", "node_ref": "ab12cd"},
            "sound": "default",
            "channelId": "node-status",
            "priority": "high",
        }
        for token in tokens
    ]
    alive = [token for token in tokens if token != _token(7)]
    assert await _stored(PushToken.token) == alive
    assert await _stored(PushTicket.token) == alive


async def test_an_alert_goes_on_its_own_android_channel_and_expires_after_its_ttl(expo):
    owner = await get_or_create_magic_link_user("owner@example.com")
    [token] = await _devices(owner, 1)
    data = {"type": "anomaly_alert", "alert_id": "a1b2c3d4e5f60718"}
    alert = PushNote(
        str(owner.id), "Anomalous object nearby", "Look NE now", data, channel_id="anomaly-alerts", ttl=120
    )

    assert await push_sender.deliver([alert], now=T0) == [Delivery.ACCEPTED]
    assert expo.sent(0) == [
        {
            "to": token,
            "title": "Anomalous object nearby",
            "body": "Look NE now",
            "data": data,
            "sound": "default",
            "channelId": "anomaly-alerts",
            "priority": "high",
            "ttl": 120,
        }
    ]


async def test_rate_limits_and_server_errors_are_retried_with_backoff_and_a_refusal_is_not(expo):
    owner = await get_or_create_magic_link_user("owner@example.com")
    await _devices(owner, 1)
    expo.answers += [
        httpx.Response(429, headers={"Retry-After": "7"}, json={"errors": [{"code": "TOO_MANY_REQUESTS"}]}),
        httpx.Response(503),
    ]

    assert await push_sender.deliver([_note(owner)], now=T0) == [Delivery.ACCEPTED]
    assert len(expo.requests) == 3
    assert expo.waits[0] == 7.0
    assert 1.0 <= expo.waits[1] <= 2.0

    expo.answers.append(httpx.Response(400, json={"errors": [{"code": "VALIDATION_ERROR"}]}))
    assert await push_sender.deliver([_note(owner)], now=T0) == [Delivery.FINAL]
    assert len(expo.requests) == 4
    assert len(expo.waits) == 2


async def test_receipts_are_asked_for_once_due_and_a_device_expo_no_longer_knows_is_deleted(expo):
    owner = await get_or_create_magic_link_user("owner@example.com")
    gone, kept, later = await _devices(owner, 1, 2, 3)
    due = T0 - timedelta(minutes=20)
    await _add(
        PushTicket(id="due-gone", token=gone, created_at=due),
        PushTicket(id="due-ok", token=kept, created_at=due),
        PushTicket(id="due-unanswered", token=kept, created_at=due),
        PushTicket(id="too-old", token=later, created_at=T0 - timedelta(hours=25)),
        PushTicket(id="too-new", token=later, created_at=T0 - timedelta(minutes=5)),
    )
    expo.answers.append(httpx.Response(200, json={"data": {"due-gone": GONE, "due-ok": {"status": "ok"}}}))

    await push_sender.check_receipts(now=T0)

    assert [str(request.url) for request in expo.requests] == [RECEIPTS_URL]
    assert expo.sent(0) == {"ids": ["due-gone", "due-ok", "due-unanswered"]}
    assert await _stored(PushTicket.id) == ["due-unanswered", "too-new"]
    assert await _stored(PushToken.token) == [kept, later]


async def test_the_access_token_is_sent_and_neither_it_nor_a_push_token_is_logged(expo, monkeypatch, caplog):
    monkeypatch.setenv("EXPO_ACCESS_TOKEN", ACCESS_TOKEN)
    # As main.py holds it whatever LOG_LEVEL says: at DEBUG it writes out every
    # statement with its arguments, a stored token among them.
    caplog.set_level(logging.WARNING, logger="aiosqlite")
    caplog.set_level(logging.DEBUG)
    owner = await get_or_create_magic_link_user("owner@example.com")
    tokens = await _devices(owner, 1, 2)
    too_fast = {
        "status": "error",
        "message": f'"{tokens[0]}" is sent too much',
        "details": {"error": "MessageRateExceeded"},
    }
    expo.answers += [
        httpx.Response(500, json={"errors": [{"code": "INTERNAL_SERVER_ERROR", "message": tokens[0]}]}),
        httpx.Response(400, json={"errors": [{"code": "VALIDATION_ERROR", "message": tokens[1]}]}),
        _tickets({tokens[0]: too_fast}),
    ]

    assert await push_sender.deliver([_note(owner)], now=T0) == [Delivery.FINAL]
    assert await push_sender.deliver([_note(owner)], now=T0) == [Delivery.ACCEPTED]

    assert [request.headers["authorization"] for request in expo.requests] == [f"Bearer {ACCESS_TOKEN}"] * 3
    assert ACCESS_TOKEN not in caplog.text
    assert [token for token in tokens if token in caplog.text] == []
    # The refused device, as the log names it.
    assert "ExponentPushToken[001abc…: MessageRateExceeded" in caplog.text


async def test_a_device_whose_session_has_expired_is_skipped_before_the_session_is_pruned(expo):
    owner = await get_or_create_magic_link_user("owner@example.com")
    # The live one first: opening a session prunes those expired by then.
    live = await _devices(owner, 1)
    await _devices(owner, 2, at=T0 - timedelta(days=40))
    assert len(await _stored(UserSession.id)) == 2

    assert await push_sender.deliver([_note(owner)], now=T0) == [Delivery.ACCEPTED]
    assert [[message["to"] for message in json.loads(request.content)] for request in expo.requests] == [live]


async def test_nothing_is_sent_or_asked_while_push_notifications_are_off(expo, monkeypatch):
    monkeypatch.delenv("PUSH_NOTIFICATIONS_ENABLED")
    owner = await get_or_create_magic_link_user("owner@example.com")
    [token] = await _devices(owner, 1)
    await _add(PushTicket(id="due", token=token, created_at=T0 - timedelta(hours=1)))

    assert await push_sender.deliver([_note(owner)], now=T0) == [Delivery.FINAL]
    await push_sender.check_receipts(now=T0)
    assert expo.requests == []


async def test_a_receipts_pass_the_database_fails_logs_no_push_token(expo, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    owner = await get_or_create_magic_link_user("owner@example.com")
    [token] = await _devices(owner, 1)
    await _add(PushTicket(id="due", token=token, created_at=datetime.now(UTC) - timedelta(hours=1)))
    locks = []

    def locked_out(request: httpx.Request) -> httpx.Response:
        # Another writer holds the database past busy_timeout while Expo answers.
        locks.append(sqlite3.connect(os.environ["RETINA_DB_PATH"], timeout=0, isolation_level=None))
        locks[-1].execute("BEGIN EXCLUSIVE")
        return httpx.Response(200, json={"data": {"due": GONE}})

    expo.answers.append(locked_out)
    passes = []

    async def a_pass(*_args, **_kwargs):
        passes.append(True)
        if len(passes) > 1:
            raise asyncio.CancelledError
        return True

    monkeypatch.setattr(push_watcher, "evaluate_once", a_pass)
    monkeypatch.setattr(push_watcher, "NODE_HEALTH_CHECK_INTERVAL_S", 0)
    try:
        with pytest.raises(asyncio.CancelledError):
            await push_watcher.watch_task()
    finally:
        for lock in locks:
            lock.close()
    assert token not in caplog.text
    assert "Push watcher pass failed (OperationalError)" in caplog.text
