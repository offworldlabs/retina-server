"""The anomaly alert watcher tells each account that will see an anomalous object
once, says where to look, and never sends an alert twice."""

import asyncio
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import orjson
import pytest
from sqlalchemy import event, insert, select
from sqlalchemy.exc import OperationalError

import main
from core import sessions, users
from core.anomaly_alerts import (
    LOOK_COLUMNS,
    AnomalyAlert,
    AnomalyAlertLocation,
    AnomalyAlertObject,
    AnomalyAlertSetting,
)
from core.push import Delivery
from core.users import async_session_maker
from services import anomaly_alert_subscriptions, anomaly_alert_watcher, push_preferences
from services.anomaly_alert_source import AnomalousObject
from services.anomaly_prediction import MotionState
from services.push_config import PushNote

T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
SEC = timedelta(seconds=1)
# Made-up places in the open ocean. The object comes from 29 km north-east,
# heading for NEAR at 50 m/s and 3 km up, and is in its sky from T0 + 200 s on.
NEAR = (-30.0, -140.0)
# Inside the box around the path, but never within 20 km of it.
FAR = (-30.15, -139.65)
OUTSIDE = (-31.0, -140.0)


def approaching(object_id="ab12cd", at=T0, **extra):
    state = MotionState(-29.8, -139.8, 3000.0, at.timestamp(), 50.0, 220.0)
    return AnomalousObject(object_id, ("supersonic",), "real", state, **extra)


class Source:
    def __init__(self, objects):
        self.objects = list(objects)

    def scan(self, *, now, include_synthetic, types):
        return self.objects


class World:
    """Accounts with alerts on, the objects each pass scans, and what was sent."""

    def __init__(self):
        self.sent: list[PushNote] = []
        self.outcome = Delivery.ACCEPTED

    async def send(self, notes):
        self.sent.extend(notes)
        return [self.outcome] * len(notes)

    async def run(self, at, *objects, holder="a"):
        return await anomaly_alert_watcher.evaluate_once(
            at, started_at=T0 - timedelta(hours=1), holder=holder, source=Source(objects), send=self.send
        )


async def subscriber(email, lat, lon, *, live=False):
    """An account with alerts on from a fixed location, or from a live one its
    app session sent, and a push token."""
    user = await users.get_or_create_magic_link_user(email)
    user_id = str(user.id)
    _, session = await sessions.open_session(user, user_agent=None, ip=None, app=True)
    assert await push_preferences.register_token(user_id, session.id, f"ExponentPushToken[{email}]", "ios")
    if live:
        await anomaly_alert_subscriptions.change_settings(user_id, now=T0, enabled=True, mode="live")
        await anomaly_alert_subscriptions.store_live_location(user_id, session.id, lat, lon, 8.0, T0, now=T0)
    else:
        await anomaly_alert_subscriptions.change_settings(
            user_id, now=T0, enabled=True, mode="fixed", fixed_location=(lat, lon)
        )
    return user_id


async def rows(model):
    async with async_session_maker() as session:
        return list((await session.execute(select(model))).scalars())


def trace(alert):
    """What the alert's row still holds of where its account was."""
    held = {name: getattr(alert, name) for name in ("path_json", *LOOK_COLUMNS)}
    return {name: value for name, value in held.items() if value is not None}


class Writes:
    """The inserts and updates on anomaly_alerts that reach the database, counted by statement in each transaction."""

    def __enter__(self):
        self.committed, self.open = [], Counter()
        event.listen(users.engine.sync_engine, "before_cursor_execute", self._statement)
        event.listen(users.engine.sync_engine, "commit", self._commit)
        return self

    def __exit__(self, *exc):
        event.remove(users.engine.sync_engine, "before_cursor_execute", self._statement)
        event.remove(users.engine.sync_engine, "commit", self._commit)

    def _statement(self, conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(("INSERT INTO anomaly_alerts", "UPDATE anomaly_alerts")):
            self.open[statement.split()[0]] += 1

    def _commit(self, conn):
        self.committed.append(self.open)
        self.open = Counter()

    def total(self, verb):
        return sum(count[verb] for count in self.committed)


async def test_two_holders_send_one_alert_and_the_next_holder_none_in_the_same_episode():
    ada = await subscriber("ada@example.com", *NEAR)
    a, b = World(), World()
    assert await a.run(T0, approaching(), holder="a") is True
    assert await b.run(T0, approaching(), holder="b") is False
    # a's lease has run out; the object's episode has not.
    assert await b.run(T0 + 121 * SEC, approaching(), holder="b") is True
    assert [note.user_id for note in a.sent + b.sent] == [ada]


async def test_an_account_that_will_see_it_is_told_where_to_look_and_one_out_of_reach_is_not():
    world = World()
    ada = await subscriber("ada@example.com", *NEAR)
    await subscriber("far@example.com", *FAR)
    await world.run(T0, approaching())
    [alert] = await rows(AnomalyAlert)
    data = {"type": "anomaly_alert", "alert_id": alert.id, "object_id": "ab12cd", "az": "41.6", "el": "8.7"}
    body = "Look NE, about 10° up, in about 4 min"
    note = PushNote(
        ada, "Anomalous object nearby", body, {**data, "t": "1772442200"}, channel_id="anomaly-alerts", ttl=600
    )
    assert world.sent == [note]
    assert (alert.user_id, alert.status, alert.attempts, alert.sent_at) == (ada, "sent", 1, T0)
    path = orjson.loads(alert.path_json)
    assert len(path) == 61
    assert path[0] == pytest.approx({"t": 1772442000.0, "lat": -29.8, "lon": -139.8, "alt_m": 3000.0, "sigma_m": 92.6})


async def test_an_account_outside_every_box_around_the_path_is_never_looked_at(monkeypatch):
    await subscriber("ada@example.com", *NEAR)
    await subscriber("bob@example.com", *OUTSIDE)
    looked = []
    real = anomaly_alert_watcher.sighting

    def spy(path, lat, lon, **limits):
        looked.append((lat, lon))
        return real(path, lat, lon, **limits)

    monkeypatch.setattr(anomaly_alert_watcher, "sighting", spy)
    await World().run(T0, approaching())
    assert looked == [NEAR]


async def test_an_object_without_velocity_alerts_from_where_it_is_now():
    world = World()
    await subscriber("ada@example.com", *NEAR)
    hovering = MotionState(-30.02, -139.98, 3000.0, T0.timestamp(), None, None)
    await world.run(T0, AnomalousObject("cd34ef", ("long_hover",), "real", hovering))
    [note] = world.sent
    assert (note.body, note.ttl) == ("Look SE, about 45° up, now", 60)
    [alert] = await rows(AnomalyAlert)
    assert len(orjson.loads(alert.path_json)) == 1


async def test_one_alert_per_episode_however_many_passes_see_it(monkeypatch):
    # No cooldown: only the episode holds the repeats back.
    monkeypatch.setenv("ANOMALY_ALERT_COOLDOWN_S", "0")
    world = World()
    await subscriber("ada@example.com", *NEAR)
    for seconds in range(0, 60, 5):
        await world.run(T0 + seconds * SEC, approaching())
    assert len(world.sent) == 1


async def test_a_new_episode_inside_the_cooldown_sends_nothing():
    world = World()
    await subscriber("ada@example.com", *NEAR)
    await world.run(T0, approaching())
    later = T0 + 310 * SEC
    await world.run(later, approaching(at=later))
    assert [episode.episode_started_at for episode in await rows(AnomalyAlertObject)] == [later]
    assert len(world.sent) == 1


async def test_an_account_gets_no_more_than_the_hourly_cap():
    world = World()
    await subscriber("ada@example.com", *NEAR)
    await world.run(T0, *(approaching(f"ab12c{n}") for n in range(4)))
    assert [note.data["object_id"] for note in world.sent] == ["ab12c0", "ab12c1", "ab12c2"]


async def test_a_re_keyed_object_keeps_its_episode_and_its_alert_under_the_new_id():
    world = World()
    await subscriber("ada@example.com", *NEAR)
    await world.run(T0, approaching("mn0001"))
    await world.run(T0 + 5 * SEC, approaching("mn0002", predecessor_id="mn0001"))
    assert len(world.sent) == 1
    assert [(alert.object_id, alert.status) for alert in await rows(AnomalyAlert)] == [("mn0002", "sent")]
    assert [episode.object_id for episode in await rows(AnomalyAlertObject)] == ["mn0002"]


async def test_a_retry_for_an_object_re_keyed_in_the_same_pass_goes_out_under_the_new_id():
    world = World()
    world.outcome = Delivery.RETRY
    await subscriber("ada@example.com", *NEAR)
    await world.run(T0, approaching("mn0001"))
    await world.run(T0 + 5 * SEC, approaching("mn0002", predecessor_id="mn0001"))
    assert [note.data["object_id"] for note in world.sent] == ["mn0001", "mn0002"]


async def test_an_alert_the_sender_cannot_hand_over_goes_three_times_and_never_after_it_is_out_of_sight():
    world = World()
    world.outcome = Delivery.RETRY
    await subscriber("ada@example.com", *NEAR)
    for seconds in (0, 5, 10, 15):
        await world.run(T0 + seconds * SEC, approaching())
    assert len(world.sent) == 3
    assert [alert.status for alert in await rows(AnomalyAlert)] == ["failed"]

    # Out of sight from T0 + 620 s: a retry still owed then is dropped.
    await world.run(T0 + 20 * SEC, approaching("ef56ab", at=T0 + 20 * SEC))
    await world.run(T0 + 620 * SEC)
    assert [note.data["object_id"] for note in world.sent[3:]] == ["ef56ab"]
    assert [alert.status for alert in await rows(AnomalyAlert)] == ["failed", "failed"]


async def test_an_alert_whose_answer_was_lost_is_never_sent_again():
    world = World()
    world.outcome = Delivery.UNKNOWN
    await subscriber("ada@example.com", *NEAR)
    for seconds in (0, 5, 10):
        await world.run(T0 + seconds * SEC, approaching())
    assert len(world.sent) == 1
    assert [alert.status for alert in await rows(AnomalyAlert)] == ["unknown"]


async def test_a_pass_that_alerts_logs_no_coordinates(caplog):
    # The watcher's own logger last: each call also sets the capturing handler's level.
    caplog.set_level(logging.INFO)
    caplog.set_level(logging.DEBUG, logger=anomaly_alert_watcher.__name__)
    await subscriber("ada@example.com", *NEAR)
    await World().run(T0, approaching())
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "Anomalous object ab12cd: 1 alerts claimed" in logged
    for value in (*NEAR, -29.8, -139.8):
        for text in (str(value), f"{value:.1f}", f"{value:.2f}", f"{value:.4f}", f"{value:.6f}", str(abs(value))):
            assert text not in logged


async def test_with_alerts_inactive_the_watcher_never_starts_and_no_live_location_or_alert_is_kept(monkeypatch):
    for name in ("ANOMALY_ALERTS_ENABLED", "PUSH_NOTIFICATIONS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "restore_snapshot", lambda: {})
    monkeypatch.setattr(main, "save_snapshot", lambda: None)
    monkeypatch.setattr(main.state.node_analytics, "save_coverage_maps", lambda: None)
    watcher = AsyncMock()
    monkeypatch.setattr(anomaly_alert_watcher, "watch_task", watcher)
    fixed = await subscriber("ada@example.com", *NEAR)
    live_user = await users.get_or_create_magic_link_user("bob@example.com")
    live = str(live_user.id)
    _, session = await sessions.open_session(live_user, user_agent=None, ip=None, app=True)
    alert = {"object_id": "ab12cd", "status": "sent", "episode_started_at": T0, "created_at": T0, "first_t": T0}
    prediction = {"first_az_deg": 45.0, "first_el_deg": 30.0, "first_range_m": 5000.0, "path_json": "[]"}
    async with async_session_maker() as db, db.begin():
        await db.execute(insert(AnomalyAlertSetting).values(user_id=live, enabled=True, mode="live", updated_at=T0))
        await db.execute(
            insert(AnomalyAlertLocation).values(
                user_id=live,
                session_id=session.id,
                lat=-30.5,
                lon=-140.5,
                accuracy_m=10.0,
                observed_at=T0,
                received_at=T0,
            )
        )
        await db.execute(insert(AnomalyAlert).values(id="alert-1", user_id=fixed, last_t=T0, **alert, **prediction))

    async with asyncio.timeout(10), main.lifespan(main.app):
        pass

    assert watcher.call_count == 0
    assert await rows(AnomalyAlertLocation) == [] and await rows(AnomalyAlert) == []
    settings = {s.user_id: (s.fixed_lat, s.fixed_lon) for s in await rows(AnomalyAlertSetting)}
    assert settings == {fixed: NEAR, live: (None, None)}


async def test_a_delivered_alert_keeps_no_look_angles_and_loses_its_path_with_its_read_window(monkeypatch):
    world = World()
    await subscriber("ada@example.com", *NEAR)
    await world.run(T0, approaching())
    # Claimed and never settled, as when the process stopped between the two.
    monkeypatch.setattr(anomaly_alert_watcher, "_settle", AsyncMock())
    await world.run(T0 + 5 * SEC, approaching("cd34ef"))
    sent, stuck = await rows(AnomalyAlert)
    assert (sent.status, set(trace(sent))) == ("sent", {"path_json"})
    assert (stuck.status, set(trace(stuck))) == ("sending", {"path_json", *LOOK_COLUMNS})

    await world.run(T0 + 1810 * SEC)
    assert [(alert.status, trace(alert)) for alert in await rows(AnomalyAlert)] == [("sent", {}), ("sending", {})]


async def test_an_alert_still_to_be_sent_waits_without_path_or_look_when_its_session_ends_and_fails_after_its_horizon():
    world = World()
    world.outcome = Delivery.RETRY
    ada = await subscriber("ada@example.com", *NEAR, live=True)
    await world.run(T0, approaching())
    [alert] = await rows(AnomalyAlert)
    assert (alert.status, set(trace(alert))) == ("pending", {"path_json", *LOOK_COLUMNS})

    [where] = await rows(AnomalyAlertLocation)
    assert await sessions.revoke_session(ada, where.session_id)
    assert await rows(AnomalyAlertLocation) == []
    assert [(alert.status, trace(alert)) for alert in await rows(AnomalyAlert)] == [("pending", {})]

    # Not sent from the angles it held, and nowhere to look from now.
    world.outcome = Delivery.ACCEPTED
    await world.run(T0 + 10 * SEC, approaching(at=T0 + 10 * SEC))
    assert len(world.sent) == 1
    await world.run(T0 + 610 * SEC)
    assert [(alert.status, trace(alert)) for alert in await rows(AnomalyAlert)] == [("failed", {})]


async def test_an_alert_still_to_be_sent_waits_with_its_path_when_its_account_moves_and_is_sent_from_the_new_place():
    world = World()
    world.outcome = Delivery.RETRY
    ada = await subscriber("ada@example.com", *NEAR, live=True)
    await world.run(T0, approaching())
    [where] = await rows(AnomalyAlertLocation)
    later = T0 + 5 * SEC
    moved = await anomaly_alert_subscriptions.store_live_location(
        ada, where.session_id, -30.01, -140.0, 8.0, later, now=later
    )
    assert moved is anomaly_alert_subscriptions.LocationOutcome.STORED
    # The look angles go with the old place; the path is the object's and stays for the prediction route.
    assert [(alert.status, set(trace(alert))) for alert in await rows(AnomalyAlert)] == [("pending", {"path_json"})]

    world.outcome = Delivery.ACCEPTED
    await world.run(T0 + 10 * SEC, approaching(at=T0 + 10 * SEC))
    [alert] = await rows(AnomalyAlert)
    assert (alert.status, alert.attempts, set(trace(alert))) == ("sent", 2, {"path_json"})
    assert [(note.data["az"], note.data["el"]) for note in world.sent] == [("41.6", "8.7"), ("39.5", "8.5")]


async def test_a_push_the_sender_took_while_its_account_moved_settles_sent_and_counts_toward_the_cap(monkeypatch):
    monkeypatch.setenv("ANOMALY_ALERT_HOURLY_CAP", "1")
    world = World()
    ada = await subscriber("ada@example.com", *NEAR, live=True)
    [where] = await rows(AnomalyAlertLocation)
    send = world.send

    async def send_as_the_phone_reports_a_move(notes):
        answered = await send(notes)
        await anomaly_alert_subscriptions.store_live_location(ada, where.session_id, -30.01, -140.0, 8.0, T0, now=T0)
        return answered

    world.send = send_as_the_phone_reports_a_move
    await world.run(T0, approaching())
    world.send = send
    await world.run(T0 + 5 * SEC, approaching("cd34ef", at=T0 + 5 * SEC))
    assert [(alert.object_id, alert.status) for alert in await rows(AnomalyAlert)] == [("ab12cd", "sent")]
    assert [note.data["object_id"] for note in world.sent] == ["ab12cd"]


async def test_an_account_that_moves_while_the_claims_commit_is_sent_nothing_from_where_it_was_and_one_alert_after(
    monkeypatch,
):
    monkeypatch.setattr(anomaly_alert_watcher, "CLAIM_CHUNK", 2)
    accounts = [await subscriber(f"u{n}@example.com", *NEAR, live=True) for n in range(3)]
    mover = min(accounts)
    [where] = [place for place in await rows(AnomalyAlertLocation) if place.user_id == mover]
    world = World()
    sleep = asyncio.sleep
    moved = []

    async def sleep_and_the_phone_reports_a_move(seconds, *args):
        if seconds == anomaly_alert_watcher.CHUNK_PAUSE_S and not moved:
            moved.append(seconds)
            await anomaly_alert_subscriptions.store_live_location(
                mover, where.session_id, -30.01, -140.0, 8.0, T0, now=T0
            )
        return await sleep(seconds, *args)

    monkeypatch.setattr(anomaly_alert_watcher.asyncio, "sleep", sleep_and_the_phone_reports_a_move)
    await world.run(T0, approaching())
    assert moved and sorted(note.user_id for note in world.sent) == sorted(set(accounts) - {mover})
    [waiting] = [alert for alert in await rows(AnomalyAlert) if alert.user_id == mover]
    assert (waiting.status, waiting.attempts, waiting.first_t) == ("pending", 0, None)

    await world.run(T0 + 5 * SEC, approaching(at=T0 + 5 * SEC))
    assert [note.user_id for note in world.sent].count(mover) == 1
    [alert] = [alert for alert in await rows(AnomalyAlert) if alert.user_id == mover]
    assert (alert.status, alert.attempts) == ("sent", 1)


async def test_an_account_alerted_from_its_live_location_keeps_its_alerts_look_when_it_edits_its_unused_fixed_point():
    world = World()
    world.outcome = Delivery.RETRY
    ada = await subscriber("ada@example.com", *NEAR, live=True)
    await world.run(T0, approaching())
    await anomaly_alert_subscriptions.change_settings(ada, now=T0, fixed_location=FAR, max_distance_km=15.0)
    [alert] = await rows(AnomalyAlert)
    assert (alert.status, set(trace(alert))) == ("pending", {"path_json", *LOOK_COLUMNS})


async def test_claims_committed_before_a_failure_later_in_the_pass_are_given_back_and_each_sent_once_after(monkeypatch):
    monkeypatch.setattr(anomaly_alert_watcher, "CLAIM_CHUNK", 1)
    world = World()
    for n in range(2):
        await subscriber(f"u{n}@example.com", *NEAR)
    sleep = asyncio.sleep

    async def the_next_chunk_fails(seconds, *args):
        if seconds != anomaly_alert_watcher.CHUNK_PAUSE_S:
            return await sleep(seconds, *args)
        monkeypatch.setattr(anomaly_alert_watcher.asyncio, "sleep", sleep)
        raise OperationalError("INSERT INTO anomaly_alerts", {}, Exception("database is locked"))

    monkeypatch.setattr(anomaly_alert_watcher.asyncio, "sleep", the_next_chunk_fails)
    with pytest.raises(OperationalError):
        await world.run(T0, approaching())
    assert [(alert.status, alert.attempts) for alert in await rows(AnomalyAlert)] == [("pending", 0)]

    await world.run(T0 + 5 * SEC, approaching(at=T0 + 5 * SEC))
    assert len({note.user_id for note in world.sent}) == len(world.sent) == 2
    assert [(alert.status, alert.attempts) for alert in await rows(AnomalyAlert)] == [("sent", 1), ("sent", 1)]


async def test_an_account_that_moved_while_its_sighting_was_worked_out_is_not_alerted_from_where_it_was(monkeypatch):
    world = World()
    ada = await subscriber("ada@example.com", *NEAR, live=True)
    [where] = await rows(AnomalyAlertLocation)
    real = anomaly_alert_subscriptions.candidates

    async def and_then_moves(boxes, *, now):
        found = await real(boxes, now=now)
        await anomaly_alert_subscriptions.store_live_location(ada, where.session_id, -30.01, -140.0, 8.0, now, now=now)
        return found

    monkeypatch.setattr(anomaly_alert_subscriptions, "candidates", and_then_moves)
    await world.run(T0, approaching())
    assert world.sent == [] and await rows(AnomalyAlert) == []


async def test_claims_commit_in_chunks_before_the_one_send_and_a_steady_pass_claims_for_nobody_told():
    world = World()
    for n in range(120):
        await subscriber(f"u{n}@example.com", *NEAR)
    sends = []
    send = world.send

    async def counted_send(notes):
        sends.append((len(notes), counted.total("INSERT")))
        return await send(notes)

    world.send = counted_send
    with Writes() as counted:
        await world.run(T0, approaching())
    claims = [count["INSERT"] for count in counted.committed if count["INSERT"]]
    assert (claims, sends) == ([50, 50, 20], [(120, 120)])
    assert max(sum(count.values()) for count in counted.committed) == 50

    with Writes() as steady:
        await world.run(T0 + 5 * SEC, approaching())
    # The pass's own sweeps of old alerts and of retries, none of them for an account.
    assert (steady.total("INSERT"), steady.total("UPDATE")) == (0, 3)
    assert len(world.sent) == 120


async def test_a_steady_pass_claims_for_no_account_at_its_cap_whatever_second_object_it_could_see(monkeypatch):
    monkeypatch.setenv("ANOMALY_ALERT_HOURLY_CAP", "1")
    world = World()
    for n in range(60):
        await subscriber(f"u{n}@example.com", *NEAR)
    await world.run(T0, approaching())
    with Writes() as steady:
        await world.run(T0 + 5 * SEC, approaching(at=T0 + 5 * SEC), approaching("cd34ef", at=T0 + 5 * SEC))
    assert (steady.total("INSERT"), steady.total("UPDATE")) == (0, 3)
    assert len(world.sent) == 60
