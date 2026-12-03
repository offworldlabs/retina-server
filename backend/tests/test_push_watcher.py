"""The offline watcher tells a node's current owner once when it goes dark and
once when it is back, never anybody else, and never twice."""

import asyncio
import json
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

import main
from core import sessions, state, users
from core.push import Delivery, NodePushEpisode, NodePushMute, NotificationPreference, PushLease
from core.users import async_session_maker
from services import push_preferences, push_sender, push_watcher
from services.push_config import PushNote
from tests.ownership_helpers import own_registered_node

T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)


def up(at):
    return {"status": "active", "last_heartbeat": at.isoformat()}


def dark(heard):
    return {"status": "disconnected", "last_heartbeat": heard.isoformat()}


def offline(user_id, ref, body):
    return PushNote(user_id, f"Node {ref} is offline", body, {"type": "node_offline", "node_ref": ref})


def online(user_id, ref, body):
    return PushNote(user_id, f"Node {ref} is back online", body, {"type": "node_online", "node_ref": ref})


async def rows(model):
    async with async_session_maker() as session:
        return list((await session.execute(select(model))).scalars())


async def add(*records):
    async with async_session_maker() as session:
        session.add_all(records)
        await session.commit()


class Fleet:
    """Owners, their nodes as the server last heard them, and what was sent."""

    def __init__(self):
        self.sent: list[PushNote] = []

    async def send(self, notes):
        self.sent.extend(notes)
        return [Delivery.ACCEPTED] * len(notes)

    async def owner(self, email, *nodes):
        user_id = str((await users.get_or_create_magic_link_user(email)).id)
        return user_id, [await own_registered_node(n, user_id, since=T0 - timedelta(days=1)) for n in nodes]

    async def cycle(self, at, holder="a", started_at=T0 - timedelta(hours=1), **nodes):
        state.connected_nodes.update(nodes)
        return await push_watcher.evaluate_once(at, started_at=started_at, holder=holder, send=self.send)


@pytest.fixture
def fleet(monkeypatch):
    monkeypatch.setenv("PUSH_OFFLINE_COOLDOWN_S", "3600")
    return Fleet()


async def test_nothing_runs_in_the_startup_grace_and_a_first_sighting_is_silent(fleet):
    await fleet.owner("a@example.com", "n1")
    assert await fleet.cycle(T0 + timedelta(seconds=149), started_at=T0, n1=dark(T0 - 10 * MIN)) is False
    assert await rows(PushLease) == [] and await rows(NodePushEpisode) == []
    assert await fleet.cycle(T0 + timedelta(seconds=150), started_at=T0) is True
    assert [(e.status, e.offline_since) for e in await rows(NodePushEpisode)] == [("offline", T0 - 10 * MIN)]
    assert await fleet.cycle(T0 + 4 * MIN, started_at=T0, n1=up(T0 + 4 * MIN)) is True
    assert [e.status for e in await rows(NodePushEpisode)] == ["online"]
    assert fleet.sent == []


async def test_one_offline_push_per_episode_then_one_back_online(fleet):
    user_id, (ref,) = await fleet.owner("a@example.com", "n1")
    await fleet.cycle(T0, n1=up(T0))
    await fleet.cycle(T0 + 5 * MIN, n1=dark(T0))
    # Past the cooldown and still dark: the same episode.
    await fleet.cycle(T0 + 120 * MIN, n1=dark(T0))
    await fleet.cycle(T0 + 121 * MIN, n1=up(T0 + 121 * MIN))
    assert fleet.sent == [
        PushNote(
            user_id,
            f"Node {ref} is offline",
            "RETINA has not heard from it for 5 minutes.",
            {"type": "node_offline", "node_ref": ref},
        ),
        PushNote(
            user_id,
            f"Node {ref} is back online",
            "It was offline for 2 hours.",
            {"type": "node_online", "node_ref": ref},
        ),
    ]


async def test_a_flapping_node_costs_one_offline_push_per_cooldown(fleet):
    user_id, (ref,) = await fleet.owner("a@example.com", "n1")
    await fleet.cycle(T0, n1=up(T0))
    await fleet.cycle(T0 + 3 * MIN, n1=dark(T0))
    await fleet.cycle(T0 + 5 * MIN, n1=up(T0 + 5 * MIN))
    await fleet.cycle(T0 + 13 * MIN, n1=dark(T0 + 10 * MIN))
    await fleet.cycle(T0 + 15 * MIN, n1=up(T0 + 15 * MIN))
    await fleet.cycle(T0 + 63 * MIN, n1=dark(T0 + 60 * MIN))
    assert fleet.sent == [
        offline(user_id, ref, "RETINA has not heard from it for 3 minutes."),
        online(user_id, ref, "It was offline for 5 minutes."),
        offline(user_id, ref, "RETINA has not heard from it for 3 minutes."),
    ]


async def test_an_outage_the_cooldown_held_is_told_when_it_ends_and_never_holds_a_new_owner(fleet):
    a, (ref1, ref2) = await fleet.owner("a@example.com", "n1", "n2")
    b, _ = await fleet.owner("b@example.com")
    await fleet.cycle(T0, n1=up(T0), n2=up(T0))
    await fleet.cycle(T0 + 3 * MIN, n1=dark(T0))
    await fleet.cycle(T0 + 4 * MIN, n2=dark(T0 + MIN))
    await fleet.cycle(T0 + 5 * MIN, n1=up(T0 + 5 * MIN))
    await fleet.cycle(T0 + 6 * MIN, n2=up(T0 + 6 * MIN))
    await own_registered_node("n2", b, since=T0 + 7 * MIN)
    # n1 falls silent again inside the cooldown of a's push at T0 + 3 min, and stays so.
    await fleet.cycle(T0 + 13 * MIN, n1=dark(T0 + 10 * MIN))
    await fleet.cycle(T0 + 20 * MIN, n2=dark(T0 + 17 * MIN))
    for minutes in (62, 63, 120):
        await fleet.cycle(T0 + minutes * MIN)
    assert fleet.sent == [
        offline(a, ref1, "RETINA has not heard from it for 3 minutes."),
        offline(a, ref2, "RETINA has not heard from it for 3 minutes."),
        online(a, ref1, "It was offline for 5 minutes."),
        online(a, ref2, "It was offline for 5 minutes."),
        offline(b, ref2, "RETINA has not heard from it for 3 minutes."),
        offline(a, ref1, "RETINA has not heard from it for 53 minutes."),
    ]


async def test_an_offline_push_expo_did_not_take_is_tried_again_and_only_a_taken_one_is_followed(fleet, monkeypatch):
    monkeypatch.setenv("PUSH_NOTIFICATIONS_ENABLED", "1")
    monkeypatch.setenv("EXPO_PUSH_URL", "http://expo.invalid/--/api/v2/push/send")
    a, (ref,) = await fleet.owner("a@example.com", "n1")
    _, app_session = await sessions.open_session(
        await users.get_or_create_magic_link_user("a@example.com"), user_agent=None, ip=None, app=True
    )
    assert await push_preferences.register_token(a, app_session.id, "ExponentPushToken[a-phone]", "ios")
    # A refusal, then four server errors: every attempt the sender makes in one pass.
    failures = [400, 503, 503, 503, 503]
    taken = []

    def expo(request: httpx.Request) -> httpx.Response:
        if failures:
            return httpx.Response(failures.pop(0))
        messages = json.loads(request.content)
        taken.extend((message["title"], message["body"]) for message in messages)
        return httpx.Response(200, json={"data": [{"status": "ok", "id": uuid4().hex} for _ in messages]})

    monkeypatch.setattr(push_sender, "_transport", httpx.MockTransport(expo))
    monkeypatch.setattr(push_sender, "_sleep", AsyncMock())
    fleet.send = push_sender.deliver
    await fleet.cycle(T0, n1=up(T0))
    await fleet.cycle(T0 + 3 * MIN, n1=dark(T0))
    await fleet.cycle(T0 + 5 * MIN, n1=up(T0 + 5 * MIN))
    await fleet.cycle(T0 + 13 * MIN, n1=dark(T0 + 10 * MIN))
    await fleet.cycle(T0 + 14 * MIN)
    await fleet.cycle(T0 + 15 * MIN)
    await fleet.cycle(T0 + 20 * MIN, n1=up(T0 + 20 * MIN))
    assert taken == [
        (f"Node {ref} is offline", "RETINA has not heard from it for 4 minutes."),
        (f"Node {ref} is back online", "It was offline for 10 minutes."),
    ]


async def test_a_push_whose_answer_is_lost_reaches_expo_once_and_server_errors_stop_after_five_sends(
    fleet, monkeypatch
):
    monkeypatch.setenv("PUSH_NOTIFICATIONS_ENABLED", "1")
    monkeypatch.setenv("EXPO_PUSH_URL", "http://expo.invalid/--/api/v2/push/send")
    a, _ = await fleet.owner("a@example.com", "n1")
    _, app_session = await sessions.open_session(
        await users.get_or_create_magic_link_user("a@example.com"), user_agent=None, ip=None, app=True
    )
    assert await push_preferences.register_token(a, app_session.id, "ExponentPushToken[a-phone]", "ios")
    minute = 0
    reached = []

    def expo(request: httpx.Request) -> httpx.Response:
        # Expo takes every request: its answer is lost on the way back for the
        # first hour, and is a server error after that.
        reached.append(minute)
        if minute < 60:
            raise httpx.ReadTimeout("answer lost", request=request)
        return httpx.Response(503)

    monkeypatch.setattr(push_sender, "_transport", httpx.MockTransport(expo))
    monkeypatch.setattr(push_sender, "_sleep", AsyncMock())
    fleet.send = push_sender.deliver
    for minute in range(111):
        if minute < 3 or 21 <= minute < 25 or minute >= 105:
            node = up(T0 + minute * MIN)
        else:
            node = dark(T0 if minute < 21 else T0 + 25 * MIN)
        await fleet.cycle(T0 + minute * MIN, n1=node)
    # The first outage's push once. The second's, held by the cooldown of a
    # push that may have reached the phone, five times 1, 2, 4 and 8 minutes
    # apart, each with the sender's four tries. Neither is followed.
    assert reached == [3] + [63] * 4 + [64] * 4 + [66] * 4 + [70] * 4 + [78] * 4


async def test_an_offline_push_settled_while_the_database_is_held_is_still_followed_by_back_online(fleet):
    a, (ref,) = await fleet.owner("a@example.com", "n1")
    await fleet.cycle(T0, n1=up(T0))
    holds = []

    async def taken_then_held(notes):
        fleet.sent.extend(notes)
        if not holds:
            # Another writer holds the database past busy_timeout while the pass settles.
            holds.append(sqlite3.connect(os.environ["RETINA_DB_PATH"], timeout=0, isolation_level=None))
            holds[0].execute("BEGIN EXCLUSIVE")
        return [Delivery.ACCEPTED] * len(notes)

    fleet.send = taken_then_held
    try:
        with pytest.raises(OperationalError):
            await fleet.cycle(T0 + 3 * MIN, n1=dark(T0))
    finally:
        for hold in holds:
            hold.close()
    await fleet.cycle(T0 + 10 * MIN, n1=up(T0 + 10 * MIN))
    assert fleet.sent == [
        offline(a, ref, "RETINA has not heard from it for 3 minutes."),
        online(a, ref, "It was offline for 10 minutes."),
    ]


async def test_a_push_counts_the_silence_from_the_last_heartbeat(fleet):
    a, (ref,) = await fleet.owner("a@example.com", "n1")
    await fleet.cycle(T0, n1=up(T0))
    await fleet.cycle(T0 + 3 * MIN, n1=dark(T0))
    await fleet.cycle(T0 + 5 * MIN, n1=up(T0 + 5 * MIN))
    await fleet.cycle(T0 + 13 * MIN, n1=dark(T0 + 10 * MIN))
    # Heard for a moment between two passes while its push is held, and again after it.
    await fleet.cycle(T0 + 43 * MIN, n1=dark(T0 + 40 * MIN))
    await fleet.cycle(T0 + 63 * MIN)
    await fleet.cycle(T0 + 73 * MIN, n1=dark(T0 + 70 * MIN))
    await fleet.cycle(T0 + 80 * MIN, n1=up(T0 + 80 * MIN))
    assert fleet.sent == [
        offline(a, ref, "RETINA has not heard from it for 3 minutes."),
        online(a, ref, "It was offline for 5 minutes."),
        offline(a, ref, "RETINA has not heard from it for 23 minutes."),
        online(a, ref, "It was offline for 10 minutes."),
    ]


async def test_only_the_owner_whose_tenure_saw_the_episode_hears_of_it(fleet):
    a, (ref1, _) = await fleet.owner("a@example.com", "n1", "n2")
    b, _ = await fleet.owner("b@example.com")
    await fleet.cycle(T0, n1=up(T0), n2=up(T0))
    # n2 changes hands after it fell silent, before it reads as offline.
    await own_registered_node("n2", b, since=T0 + MIN)
    await fleet.cycle(T0 + 3 * MIN, n1=dark(T0), n2=dark(T0))
    # n1 changes hands while dark.
    await own_registered_node("n1", b, since=T0 + 5 * MIN)
    await fleet.cycle(T0 + 10 * MIN, n1=up(T0 + 10 * MIN), n2=up(T0 + 10 * MIN))
    assert fleet.sent == [offline(a, ref1, "RETINA has not heard from it for 3 minutes.")]


async def test_each_account_choice_silences_its_own_push(fleet):
    a, _ = await fleet.owner("a@example.com", "n1")
    b, (ref2,) = await fleet.owner("b@example.com", "n2")
    await add(
        NotificationPreference(user_id=a, node_offline=False, node_online=True, updated_at=T0),
        NotificationPreference(user_id=b, node_offline=True, node_online=False, updated_at=T0),
    )
    await fleet.cycle(T0, n1=up(T0), n2=up(T0))
    await fleet.cycle(T0 + 3 * MIN, n1=dark(T0), n2=dark(T0))
    await fleet.cycle(T0 + 10 * MIN, n1=up(T0 + 10 * MIN), n2=up(T0 + 10 * MIN))
    assert fleet.sent == [offline(b, ref2, "RETINA has not heard from it for 3 minutes.")]


async def test_a_muted_node_is_silent_while_the_owners_other_node_still_notifies(fleet):
    a, (_, ref2) = await fleet.owner("a@example.com", "n1", "n2")
    await add(NodePushMute(user_id=a, node_id="n1", created_at=T0))
    await fleet.cycle(T0, n1=up(T0), n2=up(T0))
    await fleet.cycle(T0 + 3 * MIN, n1=dark(T0), n2=dark(T0))
    assert fleet.sent == [offline(a, ref2, "RETINA has not heard from it for 3 minutes.")]


async def test_a_second_process_waits_out_the_lease_then_takes_over(fleet):
    a, (ref,) = await fleet.owner("a@example.com", "n1")
    assert await fleet.cycle(T0, n1=up(T0)) is True
    # Renewed until T0 + 3 min, before n1 has been silent long enough.
    assert await fleet.cycle(T0 + MIN, n1=dark(T0)) is True
    assert await fleet.cycle(T0 + timedelta(seconds=150), holder="b") is False
    assert fleet.sent == [] and [e.status for e in await rows(NodePushEpisode)] == ["online"]
    assert await fleet.cycle(T0 + 3 * MIN, holder="b") is True
    assert fleet.sent == [offline(a, ref, "RETINA has not heard from it for 3 minutes.")]


async def test_one_transition_evaluated_twice_at_once_is_sent_once(fleet, monkeypatch):
    a, (ref,) = await fleet.owner("a@example.com", "n1")
    await fleet.cycle(T0, n1=up(T0))
    # Neither pass claims before both have read the node's row.
    both_read = threading.Barrier(2, timeout=5)
    lookup = push_watcher.owner_identity

    def after_both(node_id):
        both_read.wait()
        return lookup(node_id)

    monkeypatch.setattr(push_watcher, "owner_identity", after_both)
    passes = await asyncio.gather(fleet.cycle(T0 + 3 * MIN, n1=dark(T0)), fleet.cycle(T0 + 3 * MIN, n1=dark(T0)))
    assert passes == [True, True]
    assert fleet.sent == [offline(a, ref, "RETINA has not heard from it for 3 minutes.")]


async def test_the_watcher_starts_only_with_push_notifications_on(monkeypatch):
    monkeypatch.setattr(main, "restore_snapshot", lambda: {})
    monkeypatch.setattr(main, "save_snapshot", lambda: None)
    monkeypatch.setattr(main.state.node_analytics, "save_coverage_maps", lambda: None)
    watcher = AsyncMock()
    monkeypatch.setattr(push_watcher, "watch_task", watcher)
    monkeypatch.delenv("PUSH_NOTIFICATIONS_ENABLED", raising=False)
    async with asyncio.timeout(10):
        async with main.lifespan(main.app):
            pass
        assert watcher.call_count == 0
        monkeypatch.setenv("PUSH_NOTIFICATIONS_ENABLED", "1")
        async with main.lifespan(main.app):
            pass
    assert watcher.call_count == 1
