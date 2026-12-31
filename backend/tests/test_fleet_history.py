"""The fleet's daily record: services.fleet_history, its task and POST /api/admin/fleet-history/record.

One entry per node per UTC day in the fleet history file. The entries are
worked out from made-up fleet rows, reports and analytics; the route is run as
an administrator is served in a deployment, with the runtime directory moved
to a temporary one so nothing here touches a real file.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone

import orjson
import pytest

from core import runtime_config, state, users
from core.nodes import Node
from core.users import ACCESS_ASSERTION_HEADER
from services import fleet_data, fleet_history, node_auth
from services.tasks import fleet_history as task

ASSERTION = "an-access-assertion"
AS_ADMIN = {ACCESS_ASSERTION_HEADER: ASSERTION}
NOW = datetime(2026, 12, 8, 0, 1, tzinfo=UTC)
T = NOW.timestamp()
DAY = 86400
UP, QUIET = "ret0123abcd", "ret0a1b2c3d"


class _Access:
    def is_configured(self) -> bool:
        return True

    async def identity(self, token: str | None) -> str | None:
        return "operator@example.com" if token == ASSERTION else None


@pytest.fixture(autouse=True)
def _as_deployed(monkeypatch, tmp_path):
    monkeypatch.setattr(users, "AUTH_BYPASS", False)
    monkeypatch.setattr(users, "access_identity", _Access())
    monkeypatch.setattr(runtime_config, "RUNTIME_DIR", tmp_path)


def row(node_id, ref, **fields):
    return {"node_id": node_id, "node_ref": ref, "status": "active", "presence": "registry_only", **fields}


ROWS = [
    row(UP, "ndeup", first_seen_at=T - 10 * DAY, last_seen_at=T - 30),
    row(QUIET, "ndequiet", first_seen_at=T - 40 * DAY, last_seen_at=T - 3 * DAY),
]
ANALYTICS = {
    "ndeup": {
        "metrics": {
            "availability_24h": 0.9931,
            "availability_7d": 0.6455,
            "total_tracks": 1200,
            "total_detections": 50_000,
            "avg_snr": 8.04,
        }
    },
    "ndequiet": {"metrics": {"availability_24h": 0.0, "availability_7d": 0.2, "total_tracks": 10}},
}
REPORTS = [
    {
        "node_id": UP,
        "state": "streaming",
        "health": {"cpu_pct": 41.5, "disk_free_mb": 20480, "temp_c": 55.0},
        "versions": {"owl_os": "v0.20.0", "retina_node": "v0.4.9.0"},
        "errors": [
            {"at": datetime.fromtimestamp(T - 3600, UTC).isoformat(), "message": "recent"},
            {"at": datetime.fromtimestamp(T - 3 * DAY, UTC).isoformat(), "message": "old"},
        ],
    }
]
ISSUES = [
    {"node_id": UP, "status": "Open", "severity": "Medium"},
    {"node_id": UP, "status": "Open", "severity": "Low"},
    {"node_id": UP, "status": "Open", "severity": "Low"},
    {"node_id": UP, "status": "Closed", "severity": "High"},
    {"node_id": QUIET, "status": "Open", "severity": "Info"},
]


def test_an_issue_marked_to_follow_up_counts_as_open():
    counts = fleet_history.open_counts(
        [
            {"node_id": UP, "status": "Needs Followup", "severity": "Medium"},
            {"node_id": UP, "status": "Open", "severity": "Medium"},
            {"node_id": UP, "status": "Closed", "severity": "Medium"},
        ]
    )

    assert counts == {UP: {"Medium": 2}}


def records(**changes):
    given = {"rows": ROWS, "reports": REPORTS, "analytics": ANALYTICS, "issues": ISSUES, "previous": {}, "now": T}
    return fleet_history.day_records(**(given | changes))


class TestDayRecords:
    def test_a_node_heard_from_is_ok_with_the_days_figures(self):
        assert records()[UP] == {
            "state": "ok",
            "availability24h": 99.3,
            "availability7d": 64.5,
            "daysSinceFirstOnline": 10,
            "tracks": 1200.0,
            "detections": 50000.0,
            "avgSnr": 8.04,
            "errors24h": 1,
            "cpuPct": 41.5,
            "tempC": 55.0,
            "diskFreeGb": 20.0,
            "issues": 3,
            "issues_high": 0,
            "issues_medium": 1,
            "issues_low": 2,
            "issues_info": 0,
            "node_state": "streaming",
            "os_version": "v0.20.0",
            "retina_node": "v0.4.9.0",
        }

    def test_a_node_not_heard_from_all_day_is_down_and_keeps_only_what_is_known(self):
        quiet = records()[QUIET]

        assert quiet["state"] == "down"
        assert quiet["availability24h"] == 0.0
        assert (quiet["issues"], quiet["issues_info"]) == (1, 1)
        assert "cpuPct" not in quiet and "errors24h" not in quiet and "node_state" not in quiet

    def test_a_node_that_checked_in_but_sent_no_data_is_up(self):
        rows = [row(QUIET, "ndequiet", first_seen_at=T - 40 * DAY, last_seen_at=T - 60)]

        quiet = records(rows=rows)[QUIET]

        assert (quiet["state"], quiet["availability24h"]) == ("ok", 0.0)

    def test_a_node_never_seen_goes_by_whether_any_data_arrived(self):
        rows = [row(UP, "ndeup"), row(QUIET, "ndequiet")]

        got = records(rows=rows)

        assert (got[UP]["state"], got[QUIET]["state"]) == ("ok", "down")

    def test_without_analytics_the_last_time_it_was_seen_decides(self):
        got = records(analytics={})

        assert (got[UP]["state"], got[QUIET]["state"]) == ("ok", "down")
        assert "availability24h" not in got[UP]

    def test_the_days_errors_are_added_up_from_one_write_to_the_next(self):
        assert "errors_day" not in records()[UP]
        assert records(since=T - 2 * 3600)[UP]["errors_day"] == 1
        assert records(since=T - 1800)[UP]["errors_day"] == 0
        assert records(since=T - 2 * 3600, so_far={UP: {"errors_day": 40}})[UP]["errors_day"] == 41
        assert "errors_day" not in records(since=T - 2 * 3600)[QUIET]

    def test_a_write_that_finds_every_error_new_marks_the_count_as_a_least(self):
        def report(count, age):
            at = datetime.fromtimestamp(T - age, UTC).isoformat()
            return [REPORTS[0] | {"errors": [{"at": at, "message": "x"}] * count}]

        full = fleet_history.ERRORS_KEPT
        turned_over = records(since=T - 3600, reports=report(full, 60))[UP]
        assert (turned_over["errors_day"], turned_over["errors_day_floor"]) == (full, 1)
        assert "errors_day_floor" not in records(since=T - 3600, reports=report(full - 1, 60))[UP]
        assert "errors_day_floor" not in records(since=T - 3600, reports=report(full, 2 * 3600))[UP]
        kept = records(since=T - 2 * 3600, so_far={UP: {"errors_day": 64, "errors_day_floor": 1}})[UP]
        assert (kept["errors_day"], kept["errors_day_floor"]) == (65, 1)

    def test_the_days_share_of_a_running_total_is_what_it_grew_by(self):
        got = records(previous={UP: {"tracks": 1000, "detections": 49_000}})[UP]

        assert (got["tracks_day"], got["detections_day"]) == (200, 1000)

    def test_no_days_share_without_an_earlier_total_or_when_the_total_fell(self):
        assert "tracks_day" not in records()[UP]
        assert "tracks_day" not in records(previous={UP: {"tracks": 5000}})[UP]

    @pytest.mark.parametrize(
        "change",
        [{"status": "retired"}, {"presence": "mender_only"}, {"node_id": None}],
    )
    def test_leaves_out_what_is_not_a_node_in_service(self, change):
        assert UP not in records(rows=[ROWS[0] | change, ROWS[1]])

    def test_the_day_that_ended_is_yesterdays_date(self):
        assert fleet_history.ended_day(NOW) == "2026-12-07"


def recorded_dates():
    return {day["date"] for day in fleet_data.history()["days"]}


class TestRecordDay:
    def test_adds_a_day_in_date_order_and_keeps_the_rest(self, tmp_path):
        kept = {"releases": [{"date": "2026-12-01", "label": "OS 20"}], "first_online": {UP: "2026-08-01"}}
        days = [{"date": "2026-12-05", "nodes": {UP: {"state": "ok"}}}, {"date": "2026-12-07", "nodes": {}}]
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text(json.dumps(kept | {"days": days}))

        fleet_data.record_day("2026-12-06", {UP: {"state": "down"}})

        after = fleet_data.history()
        assert [d["date"] for d in after["days"]] == ["2026-12-05", "2026-12-06", "2026-12-07"]
        assert after["days"][0] == days[0]
        assert (after["releases"], after["first_online"]) == (kept["releases"], kept["first_online"])

    def test_lays_a_days_record_over_what_the_day_already_has(self):
        fleet_data.record_day("2026-12-06", {UP: {"state": "issue", "tracks_4h": 40}, QUIET: {"state": "down"}})

        fleet_data.record_day("2026-12-06", {UP: {"state": "ok", "tracks": 1200}})

        day = fleet_data.history()["days"][0]
        assert day["nodes"][UP] == {"state": "ok", "tracks_4h": 40, "tracks": 1200}
        assert day["nodes"][QUIET] == {"state": "down"}
        assert recorded_dates() == {"2026-12-06"}

    def test_will_not_write_over_a_file_it_cannot_read(self, tmp_path):
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text("{not json")

        with pytest.raises(fleet_data.FleetDataUnreadable):
            fleet_data.record_day("2026-12-06", {UP: {"state": "ok"}})
        assert (tmp_path / fleet_data.HISTORY_FILE_NAME).read_text() == "{not json"


class TestTask:
    def test_waits_until_a_minute_past_the_next_hour_utc(self):
        assert task.seconds_until_next(datetime(2026, 12, 7, 23, 0, tzinfo=UTC)) == 3600 + task.AFTER_MIDNIGHT_S
        assert task.seconds_until_next(datetime(2026, 12, 8, 0, 0, 30, tzinfo=UTC)) == 3570 + task.AFTER_MIDNIGHT_S
        assert task.seconds_until_next(datetime(2026, 12, 8, 14, 59, tzinfo=UTC)) == 60 + task.AFTER_MIDNIGHT_S

    def test_only_the_first_hour_of_a_day_closes_the_day_before(self):
        assert task.closes_a_day(datetime(2026, 12, 8, 0, 1, tzinfo=UTC)) is True
        assert task.closes_a_day(datetime(2026, 12, 8, 1, 1, tzinfo=UTC)) is False
        assert task.closes_a_day(datetime(2026, 12, 7, 19, 1, tzinfo=timezone(timedelta(hours=-5)))) is True

    @pytest.mark.parametrize("value,on", [(None, True), ("1", True), ("0", False), ("false", False), ("off", False)])
    def test_is_on_unless_switched_off(self, monkeypatch, value, on):
        monkeypatch.delenv("FLEET_HISTORY_ENABLED", raising=False)
        if value is not None:
            monkeypatch.setenv("FLEET_HISTORY_ENABLED", value)

        assert task.enabled() is on

    def test_switched_off_it_returns_at_once(self, monkeypatch):
        monkeypatch.setenv("FLEET_HISTORY_ENABLED", "0")

        assert asyncio.run(asyncio.wait_for(task.fleet_history_task(), timeout=1)) is None

    def test_a_boot_long_after_midnight_does_not_record_the_day_that_ended(self):
        late = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)

        assert asyncio.run(task.catch_up(late)) is False
        assert recorded_dates() == set()

    def test_a_boot_soon_after_midnight_leaves_a_day_already_recorded(self):
        fleet_data.record_day("2026-12-07", {UP: {"state": "ok"}})

        assert asyncio.run(task.catch_up(NOW)) is False


class TestTaskRecords:
    @pytest.fixture
    def _on_the_test_database(self, node_session, monkeypatch):
        """The task opens its own session; here that is the per-test one."""

        class _Session:
            async def __aenter__(self):
                return node_session

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(users, "async_session_maker", lambda: _Session())

    async def test_records_the_day_that_ended_for_every_node(self, node_session, _on_the_test_database, monkeypatch):
        node = Node(node_id=UP, node_ref=node_auth.mint_node_ref())
        node_session.add(node)
        await node_session.commit()
        published = {"nodes": {node.node_ref: {"metrics": {"availability_24h": 0.0}}}}
        monkeypatch.setattr(state, "latest_analytics_bytes", orjson.dumps(published))

        await task.record_ended_day(NOW)

        day = fleet_data.history()["days"][0]
        assert day["date"] == "2026-12-07"
        assert day["nodes"][UP]["state"] == "down"

    async def test_an_hour_in_the_day_updates_the_day_in_progress_only(self, _on_the_test_database):
        await task.run_once(datetime(2026, 12, 8, 14, 1, tzinfo=UTC))

        assert recorded_dates() == {"2026-12-08"}

    async def test_each_hour_writes_over_the_one_before(self, node_session, _on_the_test_database, monkeypatch):
        node = Node(node_id=UP, node_ref=node_auth.mint_node_ref())
        node_session.add(node)
        await node_session.commit()
        for hour, tracks in ((14, 5), (15, 9)):
            published = {"nodes": {node.node_ref: {"metrics": {"availability_24h": 1.0, "total_tracks": tracks}}}}
            monkeypatch.setattr(state, "latest_analytics_bytes", orjson.dumps(published))
            await task.run_once(datetime(2026, 12, 8, hour, 1, tzinfo=UTC))

        (day,) = fleet_data.history()["days"]
        assert day["nodes"][UP]["tracks"] == 9
        assert day["recorded_at"] == "2026-12-08T15:01:00+00:00"

    async def test_the_first_hour_of_a_day_closes_the_day_before_and_opens_the_new_one(self, _on_the_test_database):
        await task.run_once(NOW)

        assert recorded_dates() == {"2026-12-07", "2026-12-08"}

    async def test_an_hour_that_fails_is_left_for_the_next(self, _on_the_test_database, tmp_path):
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text("{not json")

        await task.run_once(datetime(2026, 12, 8, 14, 1, tzinfo=UTC))

        assert (tmp_path / fleet_data.HISTORY_FILE_NAME).read_text() == "{not json"

    async def test_a_day_that_cannot_be_closed_is_tried_three_times(self, _on_the_test_database, tmp_path):
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text("{not json")
        waits = []

        async def sleep(seconds):
            waits.append(seconds)

        await task.run_once(NOW, sleep)

        assert waits == [task.RETRY_S] * 3

    async def test_a_boot_soon_after_midnight_records_a_day_that_is_missing(self, _on_the_test_database):
        assert await task.catch_up(NOW) is True
        assert recorded_dates() == {"2026-12-07"}

    async def test_analytics_that_cannot_be_read_do_not_stop_the_record(self, _on_the_test_database, monkeypatch):
        monkeypatch.setattr(state, "latest_analytics_bytes", b"not json")

        await task.record_ended_day(NOW)

        assert recorded_dates() == {"2026-12-07"}


class TestIssueCheck:
    """Closing a day checks its issues; the hourly write and the page's Refresh do not."""

    @pytest.fixture(autouse=True)
    def _on_the_test_database(self, node_session, monkeypatch):
        class _Session:
            async def __aenter__(self):
                return node_session

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(users, "async_session_maker", lambda: _Session())

    @pytest.fixture
    async def silent(self, node_session):
        """A node the server last heard from three days before NOW."""
        heard = NOW - timedelta(days=3)
        node = Node(node_id=QUIET, node_ref=node_auth.mint_node_ref(), first_seen_at=heard - timedelta(days=60))
        node.last_seen_at = heard
        node_session.add(node)
        await node_session.commit()
        return node

    async def test_closing_a_day_opens_an_issue_for_a_silent_node_and_counts_it(self, silent):
        await task.record_ended_day(NOW)

        (issue,) = fleet_data.issues()["issues"]
        assert (issue["node_id"], issue["issue"], issue["severity"], issue["status"]) == (
            QUIET,
            "Offline",
            "Medium",
            "Open",
        )
        assert issue["occurred"] == "2026-12-07"
        entry = fleet_data.history()["days"][0]["nodes"][QUIET]
        assert (entry["issues"], entry["issues_medium"]) == (1, 1)

    async def test_the_next_day_keeps_it_going_and_its_return_closes_it(self, silent, node_session):
        await task.record_ended_day(NOW)
        await task.record_ended_day(NOW + timedelta(days=1))
        (issue,) = fleet_data.issues()["issues"]
        assert (issue["status"], issue["last_seen"]) == ("Open", "2026-12-08")

        silent.last_seen_at = NOW + timedelta(days=2) - timedelta(minutes=5)
        await node_session.commit()
        await task.record_ended_day(NOW + timedelta(days=2))

        (issue,) = fleet_data.issues()["issues"]
        assert (issue["status"], issue["closed_on"]) == ("Closed", "2026-12-09")
        assert fleet_data.history()["days"][-1]["nodes"][QUIET]["issues"] == 0

    async def test_the_types_and_rules_on_file_are_applied(self, silent, tmp_path):
        fleet_data.update_node(QUIET, {"type": "Lab"}, "someone")

        await task.record_ended_day(NOW)

        assert fleet_data.issues()["issues"][0]["severity"] == "Low"

    async def test_the_hourly_write_checks_nothing(self, silent):
        await task.record_today(NOW)

        assert fleet_data.issues()["issues"] == []

    async def test_a_boot_soon_after_midnight_checks_a_day_only_its_hours_have_written(self, silent):
        await task.record_today(NOW - timedelta(hours=1))

        assert await task.catch_up(NOW + timedelta(minutes=3)) is True
        assert [issue["issue"] for issue in fleet_data.issues()["issues"]] == ["Offline"]
        assert await task.catch_up(NOW + timedelta(minutes=9)) is False

    async def test_switched_off_the_day_is_recorded_without_the_check(self, silent, monkeypatch):
        monkeypatch.setenv("FLEET_ISSUES_ENABLED", "0")

        await task.record_ended_day(NOW)

        assert fleet_data.issues()["issues"] == []
        assert recorded_dates() == {"2026-12-07"}

    async def test_issues_that_cannot_be_read_do_not_stop_the_record(self, silent, tmp_path, monkeypatch):
        def unreadable(*_args, **_kwargs):
            raise fleet_data.FleetDataUnreadable("gone")

        monkeypatch.setattr(fleet_data, "apply_findings", unreadable)

        await task.record_ended_day(NOW)

        assert recorded_dates() == {"2026-12-07"}

    async def test_a_day_with_no_output_opens_a_tracker_issue(self, node_session, monkeypatch):
        node = Node(node_id=UP, node_ref=node_auth.mint_node_ref(), first_seen_at=NOW - timedelta(days=60))
        node_session.add(node)
        await node_session.commit()

        def publish(detections, tracks):
            metrics = {"availability_24h": 1.0, "total_detections": detections, "total_tracks": tracks}
            monkeypatch.setattr(
                state, "latest_analytics_bytes", orjson.dumps({"nodes": {node.node_ref: {"metrics": metrics}}})
            )

        for day, totals in enumerate([(1000, 50), (1000, 50), (1400, 50), (1900, 60)]):
            node.last_seen_at = NOW + timedelta(days=day) - timedelta(minutes=1)
            await node_session.commit()
            publish(*totals)
            await task.record_ended_day(NOW + timedelta(days=day))

        issues = [(i["issue"], i["occurred"], i.get("closed_on")) for i in fleet_data.issues()["issues"]]
        assert issues == [
            ("Tracker: no data", "2026-12-08", "2026-12-09"),
            ("Tracker: no tracks", "2026-12-09", "2026-12-10"),
        ]


class TestRoute:
    URL = "/api/admin/fleet-history/record"

    async def test_records_the_fleet_as_it_stands_under_todays_date(self, node_session, node_client, monkeypatch):
        node = Node(node_id=UP, node_ref=node_auth.mint_node_ref())
        node_session.add(node)
        await node_session.commit()
        published = {"nodes": {node.node_ref: {"metrics": {"availability_24h": 1.0, "total_tracks": 7}}}}
        monkeypatch.setattr(state, "latest_analytics_bytes", orjson.dumps(published))

        r = node_client.post(self.URL, headers=AS_ADMIN)

        assert r.status_code == 200, r.text
        today = datetime.now(UTC).date().isoformat()
        assert r.json() == {"date": today, "nodes": 1}
        day = node_client.get("/api/admin/fleet-history", headers=AS_ADMIN).json()["days"][0]
        assert day["date"] == today
        assert day["nodes"][UP]["state"] == "ok"
        assert day["nodes"][UP]["availability24h"] == 100.0
        assert day["nodes"][UP]["tracks"] == 7

    def test_needs_an_administrator(self, node_client):
        assert node_client.post(self.URL).status_code == 401

    def test_an_unreadable_history_is_an_error_and_is_left_alone(self, node_client, tmp_path):
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text("{not json")

        assert node_client.post(self.URL, headers=AS_ADMIN).status_code == 500
        assert (tmp_path / fleet_data.HISTORY_FILE_NAME).read_text() == "{not json"

    def test_with_no_nodes_it_records_an_empty_day_under_todays_date(self, node_client):
        r = node_client.post(self.URL, headers=AS_ADMIN)

        assert r.status_code == 200, r.text
        today = datetime.now(UTC).date().isoformat()
        assert r.json() == {"date": today, "nodes": 0}
        assert recorded_dates() == {today}
