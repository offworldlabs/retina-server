"""Anomaly alerts: what an account subscribes with, and how the deployment
configures them (services/anomaly_alert_config.py)."""

import asyncio
import json
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import insert, select, update

import main
from core import users
from core.anomaly_alerts import AnomalyAlert, AnomalyAlertLocation, AnomalyAlertSetting
from core.auth import create_magic_link
from core.rate_counters import RateCounter
from core.users import User, UserSession, async_session_maker
from services import anomaly_alert_config, anomaly_alert_subscriptions, registry_mirror, state_snapshot
from services.anomaly_alert_subscriptions import Subscriber
from tests.owner_helpers import real_sessions, user_id_of


def test_alert_types_reads_a_loose_list_and_warns_without_the_value_when_it_names_none(monkeypatch, caplog):
    monkeypatch.setattr(anomaly_alert_config, "_warned", set())
    monkeypatch.delenv("ANOMALY_ALERT_TYPES", raising=False)
    assert anomaly_alert_config.alert_types() is None

    monkeypatch.setenv("ANOMALY_ALERT_TYPES", " Supersonic, long_hover,,")
    assert anomaly_alert_config.alert_types() == frozenset({"supersonic", "long_hover"})

    monkeypatch.setenv("ANOMALY_ALERT_TYPES", ",, ")
    with caplog.at_level(logging.WARNING, logger=anomaly_alert_config.__name__):
        assert anomaly_alert_config.alert_types() is None
    [record] = caplog.records
    assert "ANOMALY_ALERT_TYPES" in record.getMessage()
    assert ",," not in record.getMessage()


def test_alerts_are_active_only_when_both_flags_are_exactly_1(monkeypatch):
    monkeypatch.setenv("ANOMALY_ALERTS_ENABLED", "1")
    monkeypatch.delenv("PUSH_NOTIFICATIONS_ENABLED", raising=False)
    assert anomaly_alert_config.active() is False

    monkeypatch.setenv("PUSH_NOTIFICATIONS_ENABLED", "1")
    assert anomaly_alert_config.active() is True

    monkeypatch.setenv("ANOMALY_ALERTS_ENABLED", "true")
    assert anomaly_alert_config.active() is False


# ── The account's routes, and who the watcher can alert ──────────────────────

ALERTS = "/api/auth/me/anomaly-alerts"
LOCATION = "/api/auth/me/anomaly-alerts/location"
PREDICTION = "/api/auth/me/anomaly-alerts/predictions/a1b2c3d4e5f60718"
ADA = "ada@example.com"
BOB = "bob@example.com"
# Made-up places in the open ocean.
SEA = {"lat": -30.0, "lon": -140.0}
BOX = (-31.0, -29.0, -141.0, -139.0)
OFF = {
    "enabled": False,
    "mode": "live",
    "fixed_location": None,
    "max_distance_km": None,
    "max_range_km": 20.0,
    "live_location_at": None,
    "available": True,
}


@pytest.fixture
def on(client, monkeypatch):
    """The client, with real sessions and anomaly alerts running."""
    real_sessions(monkeypatch)
    monkeypatch.setenv("ANOMALY_ALERTS_ENABLED", "1")
    monkeypatch.setenv("PUSH_NOTIFICATIONS_ENABLED", "1")
    return client


class _AccessVerifier:
    def is_configured(self):
        return True

    async def identity(self, token):
        return "admin@example.com" if token else None


AS_ACCESS = {"Cf-Access-Jwt-Assertion": "a-token"}


def _app_sign_in(client, email: str) -> tuple[dict[str, str], str]:
    """Sign `email` in as the app does: its bearer header, and its session's id."""
    link = asyncio.run(create_magic_link(email))
    token = client.post("/api/auth/magic-link/consume", json={"token": link, "client": "app"}).json()["session_token"]
    bearer = {"Authorization": f"Bearer {token}"}
    [session_id] = [s["id"] for s in client.get("/api/auth/me/sessions", headers=bearer).json() if s["current"]]
    return bearer, session_id


def _stored(*columns) -> list[tuple]:
    async def _go():
        async with async_session_maker() as session:
            return sorted(tuple(row) for row in await session.execute(select(*columns)))

    return asyncio.run(_go())


def _run(statement) -> None:
    async def _go():
        async with async_session_maker() as session, session.begin():
            await session.execute(statement)

    asyncio.run(_go())


def _locations() -> list[tuple]:
    rows = AnomalyAlertLocation
    return _stored(rows.user_id, rows.session_id, rows.lat, rows.lon, rows.accuracy_m)


def _fix(seconds_ago: float = 60.0, **values: float) -> dict[str, float]:
    return {**SEA, "accuracy_m": 25.0, "observed_at": time.time() - seconds_ago, **values}


def _alert(user_id: str, **values):
    """An alert the watcher sent the account."""
    now = datetime.now(UTC)
    sent = {"id": secrets.token_hex(8), "episode_started_at": now, "created_at": now, "first_t": now, "last_t": now}
    angles = {"first_az_deg": 90.0, "first_el_deg": 10.0, "first_range_m": 8000.0}
    return insert(AnomalyAlert).values(
        {"user_id": user_id, "object_id": "abc123", "status": "sent", "path_json": "[]", **sent, **angles, **values}
    )


def test_an_account_opts_in_live_or_fixed_and_a_refused_change_stores_nothing(on):
    ada, _ = _app_sign_in(on, ADA)
    bob, _ = _app_sign_in(on, BOB)
    assert on.get(ALERTS, headers=ada).json() == OFF

    assert on.patch(ALERTS, json={"enabled": True}, headers=ada).json() == {**OFF, "enabled": True}
    fixed = {"enabled": True, "mode": "fixed", "fixed_location": SEA, "max_distance_km": 5.0}
    assert on.patch(ALERTS, json=fixed, headers=ada).json() == {**OFF, **fixed}
    assert on.get(ALERTS, headers=ada).json() == {**OFF, **fixed}

    settings = AnomalyAlertSetting
    before = _stored(settings.user_id, settings.enabled, settings.mode, settings.fixed_lat, settings.max_distance_km)
    no_place = on.patch(ALERTS, json={"enabled": True, "mode": "fixed"}, headers=bob)
    assert no_place.json() == {"detail": "Alerts from a fixed location need a fixed location"}
    assert on.patch(ALERTS, json={"fixed_location": None}, headers=ada).status_code == 422
    for distance in (0, 20.5):
        refused = on.patch(ALERTS, json={"max_distance_km": distance}, headers=ada)
        assert refused.status_code == 422
        assert "20.5" not in refused.text
    assert _stored(settings.user_id, settings.enabled, settings.mode, settings.fixed_lat, settings.max_distance_km) == (
        before
    )


def test_a_live_location_is_the_accounts_one_bound_to_the_sending_session_and_a_bad_fix_is_422(on):
    phone, phone_session = _app_sign_in(on, ADA)
    tablet, tablet_session = _app_sign_in(on, ADA)
    ada_id = user_id_of(ADA)
    on.patch(ALERTS, json={"enabled": True}, headers=phone)

    sent = _fix()
    stored = on.put(LOCATION, json=sent, headers=phone)
    assert (stored.status_code, stored.content) == (204, b"")
    assert _locations() == [(ada_id, phone_session, -30.0, -140.0, 25.0)]
    assert on.get(ALERTS, headers=tablet).json()["live_location_at"] == pytest.approx(sent["observed_at"])
    # The account's other session sends a newer fix: it replaces the first, and is bound to the tablet.
    assert on.put(LOCATION, json=_fix(lat=-30.5), headers=tablet).status_code == 204
    after = [(ada_id, tablet_session, -30.5, -140.0, 25.0)]
    assert _locations() == after
    # A fix older than the stored one arrives late: answered, and the newer one stays.
    assert on.put(LOCATION, json=_fix(seconds_ago=600, lat=-31.0), headers=phone).status_code == 204
    assert _locations() == after

    bad = (_fix(lat=90.5), _fix(lon=-180.5), _fix(accuracy_m=-1), _fix(accuracy_m=10001))
    for fix in (*bad, _fix(seconds_ago=-600), _fix(seconds_ago=21600 + 60)):
        assert on.put(LOCATION, json=fix, headers=phone).status_code == 422
    # Raw JSON tokens Python's parser reads as NaN and infinities: 422, never 500.
    for field, token in (("lat", "NaN"), ("accuracy_m", "Infinity"), ("observed_at", "1e999")):
        body = "{" + ", ".join(f'"{key}": {value}' for key, value in {**_fix(), field: token}.items()) + "}"
        answer = on.put(LOCATION, content=body, headers={**phone, "content-type": "application/json"})
        assert answer.status_code == 422
    assert _locations() == after

    on.patch(ALERTS, json={"mode": "fixed", "fixed_location": SEA}, headers=phone)
    assert _locations() == []
    fixed = on.put(LOCATION, json=_fix(), headers=phone)
    assert (fixed.status_code, fixed.json()) == (409, {"detail": "Anomaly alerts use a fixed location"})
    on.patch(ALERTS, json={"enabled": False}, headers=phone)
    off = on.put(LOCATION, json=_fix(), headers=phone)
    assert (off.status_code, off.json()) == (409, {"detail": "Anomaly alerts are off"})
    assert _locations() == []


def test_turning_alerts_off_leaves_the_account_no_coordinates_and_no_alerts(on):
    ada, _ = _app_sign_in(on, ADA)
    _app_sign_in(on, BOB)
    ada_id, bob_id = user_id_of(ADA), user_id_of(BOB)
    # Live, with a fixed location kept for later.
    on.patch(ALERTS, json={"enabled": True, "fixed_location": SEA}, headers=ada)
    assert on.put(LOCATION, json=_fix(), headers=ada).status_code == 204
    _run(_alert(ada_id))
    _run(_alert(bob_id))

    change = {"enabled": False, "mode": "fixed", "fixed_location": {"lat": -32.0, "lon": -142.0}}
    assert on.patch(ALERTS, json=change, headers=ada).json() == {**OFF, "mode": "fixed"}
    settings = AnomalyAlertSetting
    assert _stored(settings.user_id, settings.fixed_lat, settings.fixed_lon) == [(ada_id, None, None)]
    assert _locations() == []
    assert _stored(AnomalyAlert.user_id) == [(bob_id,)]


def _subscriber(client, email: str, change: dict, *, fix: dict | None = None, token: bool = True) -> tuple[str, str]:
    """Set an account up through the routes: (its id, its session's id)."""
    headers, session_id = _app_sign_in(client, email)
    assert client.patch(ALERTS, json={"enabled": True, **change}, headers=headers).status_code == 200
    if fix is not None:
        assert client.put(LOCATION, json=fix, headers=headers).status_code == 204
    if token:
        push = {"token": f"ExponentPushToken[{email}]", "platform": "ios"}
        assert client.put("/api/auth/me/push-token", json=push, headers=headers).status_code == 204
    return user_id_of(email), session_id


def test_the_watcher_gets_each_account_it_can_alert_inside_its_boxes_once(on):
    fixed = {"mode": "fixed", "fixed_location": SEA}
    fixed_id, _ = _subscriber(on, "fixed@example.com", fixed)
    near_id, _ = _subscriber(on, "near@example.com", {"max_distance_km": 5.0}, fix=_fix(lat=-29.8, lon=-139.8))
    _subscriber(on, "stale@example.com", {}, fix=_fix(seconds_ago=5 * 3600))
    _subscriber(on, "far@example.com", {"mode": "fixed", "fixed_location": {"lat": -35.0, "lon": -140.0}})
    _subscriber(on, "silent@example.com", fixed, token=False)
    off_id, _ = _subscriber(on, "off@example.com", fixed)
    _, expired_session = _subscriber(on, "expired@example.com", fixed)
    inactive_id, _ = _subscriber(on, "inactive@example.com", fixed)
    # Set directly: turning alerts off through the route also clears the location,
    # and deactivating deletes the settings, either of which would keep these out
    # for another reason.
    _run(update(AnomalyAlertSetting).where(AnomalyAlertSetting.user_id == off_id).values(enabled=False))
    _run(update(User).where(User.id == inactive_id).values(is_active=False))
    then = datetime.now(UTC)
    _run(update(UserSession).where(UserSession.id == expired_session).values(expires_at=then - timedelta(minutes=1)))

    # Two hours on: the five-hour-old fix is past six hours, the fresh one is not.
    later = then + timedelta(hours=2)
    inner = (-30.5, -29.5, -140.5, -139.5)
    found = asyncio.run(anomaly_alert_subscriptions.candidates([BOX, inner], now=later))
    expected = [Subscriber(fixed_id, -30.0, -140.0, 20000.0), Subscriber(near_id, -29.8, -139.8, 5000.0)]
    assert found == sorted(expected, key=lambda subscriber: subscriber.user_id)
    assert asyncio.run(anomaly_alert_subscriptions.candidates([], now=later)) == []

    assert asyncio.run(anomaly_alert_subscriptions.prune_stale_locations(later)) == 1
    assert _stored(AnomalyAlertLocation.user_id) == [(near_id,)]


def test_with_alerts_switched_off_nothing_is_stored_or_counted_but_turning_off_still_clears(on, monkeypatch):
    ada, _ = _app_sign_in(on, ADA)
    bob, _ = _app_sign_in(on, BOB)
    fixed = {"enabled": True, "mode": "fixed", "fixed_location": SEA}
    assert on.patch(ALERTS, json=fixed, headers=ada).status_code == 200
    _run(_alert(user_id_of(ADA)))
    counted = _stored(RateCounter.key, RateCounter.count)
    settings = AnomalyAlertSetting
    stored = _stored(settings.user_id, settings.enabled, settings.fixed_lat)

    for alerts, push in (("1", "0"), ("0", "1")):
        monkeypatch.setenv("ANOMALY_ALERTS_ENABLED", alerts)
        monkeypatch.setenv("PUSH_NOTIFICATIONS_ENABLED", push)
        unavailable = {**OFF, "available": False}
        assert on.get(ALERTS, headers=bob).json() == unavailable
        assert on.patch(ALERTS, json=fixed, headers=bob).json() == unavailable
        sent = on.put(LOCATION, json=_fix(), headers=bob)
        assert (sent.status_code, sent.content) == (204, b"")
        assert on.get(ALERTS, headers=ada).json() == {**OFF, **fixed, "available": False}
    assert _stored(settings.user_id, settings.enabled, settings.fixed_lat) == stored
    assert _locations() == []
    assert _stored(RateCounter.key, RateCounter.count) == counted

    assert on.patch(ALERTS, json={"enabled": False}, headers=ada).json() == {**OFF, "mode": "fixed", "available": False}
    assert _stored(settings.user_id, settings.enabled, settings.fixed_lat) == [(user_id_of(ADA), False, None)]
    assert _stored(AnomalyAlert.user_id) == []


def test_a_location_shows_on_no_public_read_admin_page_snapshot_or_log(on, caplog):
    # The libraries at WARNING, as main.py holds them whatever LOG_LEVEL says:
    # aiosqlite writes every statement's parameters at DEBUG. The root last, as
    # each call also sets the capturing handler's level.
    for name in main._QUIET_LIBRARIES:
        caplog.set_level(logging.WARNING, logger=name)
    caplog.set_level(logging.DEBUG)
    a, _ = _app_sign_in(on, "a@example.com")
    b, _ = _app_sign_in(on, "b@example.com")
    secret = {"lat": -41.2345, "lon": -132.4567}
    on.patch(ALERTS, json={"enabled": True, "mode": "fixed", "fixed_location": secret}, headers=a)
    on.patch(ALERTS, json={"enabled": True}, headers=b)
    assert on.put(LOCATION, json=_fix(**secret), headers=b).status_code == 204
    assert on.get(ALERTS, headers=a).json()["fixed_location"] == secret
    assert _stored(AnomalyAlertLocation.lat, AnomalyAlertLocation.lon) == [(-41.2345, -132.4567)]

    answers = [
        on.put(LOCATION, json=_fix(lat=-91.2345, lon=-132.4567), headers=b),
        on.put(LOCATION, json=_fix(**secret), headers=a),
        on.get("/api/radar/data/aircraft-live.json", params={"bbox": "-42,-133,-41,-132"}),
        on.get("/api/radar/data/receiver.json"),
    ]
    with patch("core.users.access_identity", _AccessVerifier()):
        answers.append(on.get("/api/admin/users", headers=AS_ACCESS))
        answers.append(on.get(f"/api/admin/users/{user_id_of('b@example.com')}", headers=AS_ACCESS))
    assert [answer.status_code for answer in answers] == [422, 409, 200, 200, 200, 200]
    state_snapshot.save_snapshot()
    with open(state_snapshot._SNAPSHOT_PATH) as snapshot:
        texts = [answer.text for answer in answers] + [snapshot.read()]
    logged = caplog.text + "".join(record.getMessage() + (record.exc_text or "") for record in caplog.records)
    for value in ("41.2345", "132.4567", "91.2345"):
        assert value not in logged
        assert not [text for text in texts if value in text]
    tables = {"anomaly_alert_settings", "anomaly_alert_locations", "anomaly_alerts", "anomaly_alert_objects"}
    assert not tables & {table.name for table in registry_mirror.TABLES}


def test_only_the_accounts_own_session_reads_or_changes_its_alerts(on, monkeypatch):
    calls = (
        ("GET", ALERTS, None),
        ("PATCH", ALERTS, {"enabled": True}),
        ("PUT", LOCATION, _fix()),
        ("GET", PREDICTION, None),
    )
    for method, url, body in calls:
        assert on.request(method, url, json=body).status_code == 401
        with patch("core.users.access_identity", _AccessVerifier()):
            assert on.request(method, url, json=body, headers=AS_ACCESS).status_code == 401
        monkeypatch.setattr(users, "AUTH_BYPASS", True)
        assert on.request(method, url, json=body).json() == {"detail": "Not authenticated"}
        monkeypatch.setattr(users, "AUTH_BYPASS", False)

    ada, _ = _app_sign_in(on, ADA)
    bob, _ = _app_sign_in(on, BOB)
    on.patch(ALERTS, json={"enabled": True, "fixed_location": SEA, "max_distance_km": 5.0}, headers=ada)
    assert on.put(LOCATION, json=_fix(), headers=ada).status_code == 204
    adas = on.get(ALERTS, headers=ada).json()
    ada_location = _locations()

    assert on.patch(ALERTS, json={"enabled": True, "max_distance_km": 7.0}, headers=bob).status_code == 200
    assert on.put(LOCATION, json=_fix(lat=-29.0), headers=bob).status_code == 204
    assert on.get(ALERTS, headers=ada).json() == adas
    bobs = on.get(ALERTS, headers=bob).json()
    assert (bobs["fixed_location"], bobs["max_distance_km"]) == (None, 7.0)
    assert bobs["live_location_at"] != adas["live_location_at"]
    assert [row for row in _locations() if row[0] == user_id_of(ADA)] == ada_location


def test_settings_and_location_past_their_limits_are_429_with_a_retry_after_but_turning_off_still_works(on):
    ada, _ = _app_sign_in(on, ADA)
    for _ in range(30):
        assert on.patch(ALERTS, json={"enabled": True}, headers=ada).status_code == 200
    refused = on.patch(ALERTS, json={"enabled": True}, headers=ada)
    assert refused.status_code == 429
    assert refused.headers["retry-after"].isdigit()
    assert int(refused.headers["retry-after"]) > 0
    for _ in range(60):
        assert on.put(LOCATION, json=_fix(), headers=ada).status_code == 204
    over = on.put(LOCATION, json=_fix(), headers=ada)
    assert over.status_code == 429
    assert over.headers["retry-after"].isdigit()
    off = on.patch(ALERTS, json={"enabled": False}, headers=ada)
    assert off.status_code == 200
    assert off.json()["enabled"] is False


# ── An alert's prediction, read by the account it went to ────────────────────

# Straight above SEA, at 3 km and then 30 km: in range, then past it.
PATH = [
    {"t": 1800000000.0, "lat": -30.0, "lon": -140.0, "alt_m": 3000.0, "sigma_m": 150.0},
    {"t": 1800000010.0, "lat": -30.0, "lon": -140.0, "alt_m": 30000.0, "sigma_m": 160.0},
]
NO_ALERT = {"detail": "No such alert"}
AT_SEA = {"enabled": True, "mode": "fixed", "fixed_location": SEA}


def _alerted(client, email: str, *, seconds_ago: float = 60.0) -> tuple[dict[str, str], datetime]:
    """An account with alerts on at SEA, sent the alert PREDICTION names: its bearer, and when it was raised."""
    headers, _ = _app_sign_in(client, email)
    assert client.patch(ALERTS, json=AT_SEA, headers=headers).status_code == 200
    created = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=seconds_ago)
    _run(_alert(user_id_of(email), id=PREDICTION.rsplit("/", 1)[1], created_at=created, path_json=json.dumps(PATH)))
    return headers, created


def test_the_alerted_account_reads_its_path_and_where_to_look_from_its_location(on):
    ada, created = _alerted(on, ADA)

    answer = on.get(PREDICTION, headers=ada)
    assert answer.status_code == 200
    overhead = {"t": 1800000000.0, "az_deg": 0.0, "el_deg": pytest.approx(90.0), "range_m": pytest.approx(3000.0)}
    assert answer.json() == {
        "alert_id": "a1b2c3d4e5f60718",
        "object_id": "abc123",
        "created_at": created.timestamp(),
        "path": PATH,
        "steps": [
            {**overhead, "visible": True},
            {**overhead, "t": 1800000010.0, "range_m": pytest.approx(30000.0), "visible": False},
        ],
        "first_visible": {**overhead, "visible": True},
        "best": {**overhead, "visible": True},
    }


def test_another_account_cannot_tell_an_alert_it_was_not_sent_from_none(on):
    _alerted(on, ADA)
    bob, _ = _app_sign_in(on, BOB)
    assert on.patch(ALERTS, json=AT_SEA, headers=bob).status_code == 200

    refused = on.get(PREDICTION, headers=bob)
    assert (refused.status_code, refused.json()) == (404, NO_ALERT)
    for unknown in ("0" * 16, "0" * 33):
        assert on.get(f"{ALERTS}/predictions/{unknown}", headers=bob).json() == NO_ALERT


def test_an_alert_past_its_read_window_is_404_to_its_own_account(on):
    ada, _ = _alerted(on, ADA, seconds_ago=1800 + 5)

    late = on.get(PREDICTION, headers=ada)
    assert (late.status_code, late.json()) == (404, NO_ALERT)


def test_an_alert_whose_path_was_cleared_is_404_to_its_own_account_inside_its_read_window(on):
    ada, _ = _alerted(on, ADA)
    assert on.get(PREDICTION, headers=ada).status_code == 200

    _run(update(AnomalyAlert).values(path_json=None))
    cleared = on.get(PREDICTION, headers=ada)
    assert cleared.status_code == 404
    assert cleared.json() == NO_ALERT
