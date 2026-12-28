"""The daily issue check: what the server judges from a day's record
(services.fleet_issue_rules) and how the issues file follows it
(services.fleet_data.apply_findings).
"""

import json

import pytest

from core import runtime_config
from services import fleet_data
from services import fleet_issue_rules as rules
from services.fleet_issue_rules import Finding

A, B, C, D = "ret0123abcd", "ret0a1b2c3d", "ret5e6f7a8b", "ret9c0d1e2f"
NOW = 1_800_000_000.0
HOUR = 3600
DAY = "2026-12-08"

# A node up all day and producing, long in service.
FINE = {
    "state": "ok",
    "availability24h": 100.0,
    "detections_day": 500.0,
    "tracks_day": 40.0,
    "daysSinceFirstOnline": 90,
}


@pytest.fixture(autouse=True)
def _runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_config, "RUNTIME_DIR", tmp_path)


def assess(records, last_seen=None, types=None, node_rules=()):
    heard = {node_id: NOW - 60 for node_id in records} | (last_seen or {})
    return rules.assess(records, heard, types or {}, node_rules, NOW)


class TestSilence:
    def test_a_node_heard_lately_has_neither_issue(self):
        found, clear = assess({A: FINE})

        assert found == {}
        assert {(A, rules.OFFLINE), (A, rules.OVERDUE)} <= clear

    def test_silent_past_26_hours_is_overdue_and_past_48_offline(self):
        found, clear = assess({A: FINE, B: FINE}, {A: NOW - 27 * HOUR, B: NOW - 49 * HOUR})

        assert found[(A, rules.OVERDUE)].severity == "Medium"
        assert found[(B, rules.OFFLINE)].severity == "Medium"
        assert (A, rules.OFFLINE) in clear and (B, rules.OVERDUE) in clear
        assert (A, rules.OVERDUE) not in clear

    def test_says_when_it_was_last_heard(self):
        found, _ = assess({A: FINE}, {A: NOW - 49 * HOUR})

        assert found[(A, rules.OFFLINE)].detail == "The server has not heard from it since 2027-01-13 07:00 UTC."

    def test_a_node_never_heard_from_is_not_judged(self):
        found, clear = assess({A: FINE}, {A: None})

        assert (A, rules.OFFLINE) not in found and (A, rules.OFFLINE) not in clear


class TestSeverityRules:
    def test_a_lab_is_at_most_low(self):
        found, _ = assess({A: FINE}, {A: NOW - 49 * HOUR}, {A: "Lab"})

        assert found[(A, rules.OFFLINE)].severity == "Low"

    def test_a_labs_finding_keeps_what_it_would_rate_otherwise(self):
        found, _ = assess({A: FINE, B: FINE}, {A: NOW - 49 * HOUR, B: NOW - 49 * HOUR}, {A: "Lab"})

        assert found[(A, rules.OFFLINE)].uncapped == "Medium"
        assert found[(B, rules.OFFLINE)].uncapped is None

    def test_nothing_is_kept_where_the_cap_is_not_what_holds_it(self):
        # In its grace period it is Info either way, and a rule for the node
        # caps it whatever its type.
        new, _ = assess({A: FINE | {"daysSinceFirstOnline": 3}}, {A: 0}, {A: "Lab"})
        ruled, _ = assess({A: FINE}, {A: 0}, {A: "Lab"}, [{"nodes": [A], "max_severity": "Low"}])

        assert (new[(A, rules.OFFLINE)].severity, new[(A, rules.OFFLINE)].uncapped) == ("Info", None)
        assert (ruled[(A, rules.OFFLINE)].severity, ruled[(A, rules.OFFLINE)].uncapped) == ("Low", None)

    def test_a_new_node_has_two_weeks_before_a_finding_counts(self):
        found, _ = assess(
            {A: FINE | {"daysSinceFirstOnline": 13}, B: FINE | {"daysSinceFirstOnline": 14}}, {A: 0, B: 0}
        )

        assert found[(A, rules.OFFLINE)].severity == "Info"
        assert found[(A, rules.OFFLINE)].detail.endswith("New node (grace period).")
        assert found[(B, rules.OFFLINE)].severity == "Medium"

    def test_a_retired_node_is_not_judged(self):
        found, clear = assess({A: FINE}, {A: 0}, {A: "Retired"})

        assert found == {} and clear == set()

    def test_a_rule_written_for_a_node_caps_its_issues_and_marks_them_known(self):
        found, _ = assess(
            {A: FINE, B: FINE}, {A: 0, B: 0}, node_rules=[{"nodes": [A], "max_severity": "Low", "known": True}]
        )

        assert found[(A, rules.OFFLINE)] == Finding("Low", found[(A, rules.OFFLINE)].detail, True)
        assert found[(B, rules.OFFLINE)].severity == "Medium" and not found[(B, rules.OFFLINE)].known

    def test_a_rule_kept_to_some_kinds_leaves_the_others(self):
        rule = {"nodes": [A], "issues": [rules.OFFLINE], "severity": "Info", "known": True}
        found, _ = assess({A: FINE | {"detections_day": 0.0}}, node_rules=[rule])
        offline, _ = assess({A: FINE}, {A: 0}, node_rules=[rule])

        assert found[(A, rules.NO_DATA)] == Finding("Medium", found[(A, rules.NO_DATA)].detail, False)
        assert offline[(A, rules.OFFLINE)].severity == "Info" and offline[(A, rules.OFFLINE)].known

    def test_a_rule_with_no_nodes_is_only_for_the_page(self):
        found, _ = assess(
            {A: FINE}, {A: 0}, node_rules=[{"scope": "Lab systems", "rule": "Any open issue is at most Low."}]
        )

        assert found[(A, rules.OFFLINE)].severity == "Medium"


class TestVersions:
    FLEET = {node: FINE | {"os_version": "v2", "retina_node": "r5"} for node in (A, B, C)}

    def test_the_standard_is_what_most_of_the_fleet_reports(self):
        assert rules.standard(self.FLEET | {D: {"os_version": "v1"}}, {}, "os_version") == "v2"

    def test_there_is_none_when_too_few_report_or_none_leads(self):
        assert rules.standard({A: {"os_version": "v2"}, B: {"os_version": "v2"}}, {}, "os_version") is None
        tied = {A: {"os_version": "v1"}, B: {"os_version": "v1"}, C: {"os_version": "v2"}, D: {"os_version": "v2"}}
        assert rules.standard(tied, {}, "os_version") is None

    def test_labs_and_dev_builds_do_not_set_it(self):
        fleet = self.FLEET | {D: {"os_version": "v3-dev"}}
        assert rules.standard(fleet, {A: "Lab"}, "os_version") is None

    def test_behind_the_fleet_is_medium_online_and_info_offline(self):
        behind = FINE | {"os_version": "v1", "retina_node": "r4"}
        found, clear = assess(self.FLEET | {D: behind})
        offline, _ = assess(self.FLEET | {D: behind}, {D: 0})

        assert found[(D, rules.OS_DIFFERS)] == Finding("Medium", "On v1; fleet standard is v2.")
        assert found[(D, rules.APP_DIFFERS)].severity == "Medium"
        assert (A, rules.OS_DIFFERS) in clear and (A, rules.APP_DIFFERS) in clear
        assert offline[(D, rules.OS_DIFFERS)].severity == "Info"
        assert offline[(D, rules.OS_DIFFERS)].detail.endswith("Offline, so it cannot update.")

    def test_a_dev_build_is_info_and_not_behind(self):
        found, _ = assess(self.FLEET | {D: FINE | {"os_version": "v3-dev"}})

        assert found[(D, rules.DEV_BUILD)] == Finding("Info", "On v3-dev.")
        assert (D, rules.OS_DIFFERS) not in found

    def test_a_node_reporting_no_version_is_not_judged(self):
        found, clear = assess(self.FLEET | {D: FINE})

        assert not any(node == D and kind == rules.OS_DIFFERS for node, kind in [*found, *clear])


class TestOutput:
    def test_no_detections_in_a_day_it_was_up_is_no_data(self):
        found, clear = assess({A: FINE | {"detections_day": 0.0, "tracks_day": 0.0}})

        assert found[(A, rules.NO_DATA)] == Finding("Medium", "Checked in during the day and sent no detections.")
        assert (A, rules.NO_TRACKS) in clear

    def test_detections_and_no_tracks_is_no_tracks(self):
        found, clear = assess({A: FINE | {"tracks_day": 0.0}})

        assert found[(A, rules.NO_TRACKS)] == Finding("Medium", "500 detections in the day and no tracks.")
        assert (A, rules.NO_DATA) in clear

    def test_a_producing_node_is_clear_of_both(self):
        _, clear = assess({A: FINE})

        assert {(A, rules.NO_DATA), (A, rules.NO_TRACKS)} <= clear

    def test_a_node_that_checked_in_and_sent_nothing_is_no_data_however_little_it_was_up(self):
        found, _ = assess({A: FINE | {"availability24h": 0.0, "detections_day": 0.0, "tracks_day": 0.0}})

        assert found[(A, rules.NO_DATA)].severity == "Medium"

    def test_tracks_are_not_judged_on_a_day_its_data_mostly_did_not_arrive(self):
        found, clear = assess({A: FINE | {"availability24h": 49.0, "tracks_day": 0.0}})

        assert (A, rules.NO_TRACKS) not in found and (A, rules.NO_TRACKS) not in clear
        assert (A, rules.NO_DATA) in clear

    @pytest.mark.parametrize(
        "record",
        [
            FINE | {"state": "down", "detections_day": 0.0},
            {key: value for key, value in FINE.items() if key != "detections_day"},
        ],
    )
    def test_is_not_judged_when_down_or_with_no_days_figure(self, record):
        found, clear = assess({A: record})

        assert not any(kind in (rules.NO_DATA, rules.NO_TRACKS) for _, kind in [*found, *clear])

    def test_is_not_judged_while_the_node_is_silent(self):
        found, _ = assess({A: FINE | {"detections_day": 0.0}}, {A: NOW - 30 * HOUR})

        assert list(found) == [(A, rules.OVERDUE)]


class TestApplyFindings:
    def issues(self):
        return {issue["id"]: issue for issue in fleet_data.issues()["issues"]}

    def seed(self, tmp_path, *issues, **lists):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(json.dumps({"issues": list(issues)} | lists))

    def test_a_finding_opens_an_issue(self):
        changed = fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.", True)}, set())

        (issue,) = self.issues().values()
        assert changed == {"opened": [issue["id"]], "closed": [], "seen": []}
        assert issue == {
            "id": f"{A}-offline-{DAY}",
            "node_id": A,
            "issue": "Offline",
            "status": "Open",
            "severity": "Medium",
            "auto_severity": "Medium",
            "detail": "Silent.",
            "known": True,
            "created": DAY,
            "occurred": DAY,
            "last_seen": DAY,
            "source": "server",
        }

    def test_the_same_finding_the_next_day_keeps_the_one_issue_going(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        changed = fleet_data.apply_findings("2026-12-09", {(A, "Offline"): Finding("Medium", "Still silent.")}, set())

        (issue,) = self.issues().values()
        assert changed["seen"] == [issue["id"]] and changed["opened"] == []
        assert (issue["occurred"], issue["last_seen"], issue["detail"]) == (DAY, "2026-12-09", "Still silent.")

    def test_an_issue_judged_clear_is_closed_that_day(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        changed = fleet_data.apply_findings("2026-12-09", {}, {(A, "Offline")})

        (issue,) = self.issues().values()
        assert changed["closed"] == [issue["id"]]
        assert (issue["status"], issue["closed_on"]) == ("Closed", "2026-12-09")

    def test_it_coming_back_opens_a_new_issue_beside_the_closed_one(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        fleet_data.apply_findings(DAY, {}, {(A, "Offline")})
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent again.")}, set())

        assert sorted(self.issues()) == [f"{A}-offline-{DAY}", f"{A}-offline-{DAY}-2"]
        assert [issue["status"] for issue in self.issues().values()] == ["Closed", "Open"]

    def test_an_issue_that_could_not_be_judged_is_left_open(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        changed = fleet_data.apply_findings("2026-12-09", {}, set())

        assert changed == {"opened": [], "closed": [], "seen": []}
        assert next(iter(self.issues().values()))["status"] == "Open"

    def test_a_kind_the_check_does_not_judge_is_never_touched(self, tmp_path):
        tunnel = {"id": "t", "node_id": A, "issue": "Cloudflare tunnel down", "status": "Open", "severity": "Low"}
        self.seed(tmp_path, tunnel)

        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, {(A, "Check-in overdue")})

        assert self.issues()["t"] == tunnel

    def test_what_a_labs_cap_holds_back_is_kept_with_the_issue(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Low", "Silent.", False, "Medium")}, set())
        (issue,) = self.issues().values()
        assert (issue["severity"], issue["uncapped_severity"]) == ("Low", "Medium")

        # No longer a lab by the next check: rated in full, with nothing held back.
        fleet_data.apply_findings("2026-12-09", {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        (issue,) = self.issues().values()
        assert issue["severity"] == "Medium" and "uncapped_severity" not in issue

    def test_an_issue_marked_to_follow_up_is_kept_going_and_never_closed(self, tmp_path):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        (issue,) = self.issues().values()
        fleet_data.update_issue(issue["id"], {"status": "Needs Followup"}, "operator@example.com")

        seen = fleet_data.apply_findings("2026-12-09", {(A, "Offline"): Finding("Medium", "Still silent.")}, set())
        (issue,) = self.issues().values()
        assert seen == {"opened": [], "closed": [], "seen": [issue["id"]]}
        assert (issue["status"], issue["last_seen"]) == ("Needs Followup", "2026-12-09")

        cleared = fleet_data.apply_findings("2026-12-10", {}, {(A, "Offline")})
        (issue,) = self.issues().values()
        assert cleared["closed"] == []
        assert issue["status"] == "Needs Followup" and "closed_on" not in issue

    def test_a_severity_an_operator_set_back_to_the_checks_own_still_stands(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        (issue,) = self.issues().values()
        fleet_data.update_issue(issue["id"], {"severity": "Medium"}, "operator@example.com")

        fleet_data.apply_findings("2026-12-09", {(A, "Offline"): Finding("High", "Silent.")}, set())

        (issue,) = self.issues().values()
        assert (issue["severity"], issue["auto_severity"]) == ("Medium", "High")

    def test_the_severity_follows_the_check_until_set_by_hand(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Info", "New.")}, set())
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "No longer new.")}, set())
        (issue,) = self.issues().values()
        assert issue["severity"] == "Medium"

        fleet_data.update_issue(issue["id"], {"severity": "High"}, "someone")
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Low", "Rated again.")}, set())

        (issue,) = self.issues().values()
        assert (issue["severity"], issue["auto_severity"]) == ("High", "Low")

    def test_the_follow_up_and_the_known_mark_are_the_operators(self):
        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        (issue,) = self.issues().values()
        fleet_data.update_issue(issue["id"], {"follow_up": "Asked the owner.", "known": True}, "someone")

        fleet_data.apply_findings("2026-12-09", {(A, "Offline"): Finding("Medium", "Silent.", False)}, set())

        (issue,) = self.issues().values()
        assert (issue["follow_up"], issue["known"]) == ("Asked the owner.", True)

    def test_an_issue_the_fleet_check_wrote_is_carried_on_and_its_severity_kept(self, tmp_path):
        agreed = {"id": "a", "node_id": A, "issue": "Offline", "status": "Open", "severity": "Medium"}
        by_hand = {"id": "b", "node_id": B, "issue": "Acknowledged: Offline", "status": "Open", "severity": "Info"}
        self.seed(tmp_path, agreed, by_hand)

        found = {(A, "Offline"): Finding("Medium", "Silent."), (B, "Offline"): Finding("Medium", "Silent.")}
        changed = fleet_data.apply_findings(DAY, found, set())

        issues = self.issues()
        assert changed == {"opened": [], "closed": [], "seen": ["a", "b"]}
        assert issues["a"]["auto_severity"] == "Medium"
        assert issues["b"]["severity"] == "Info" and "auto_severity" not in issues["b"]
        assert issues["b"]["issue"] == "Acknowledged: Offline"

    def test_a_kind_that_stands_for_others_is_kept_going_by_them_and_closed_with_them(self, tmp_path):
        mender = {
            "id": "m",
            "node_id": A,
            "issue": "Radar server not receiving data",
            "status": "Open",
            "severity": "Medium",
        }
        self.seed(tmp_path, mender)

        changed = fleet_data.apply_findings(
            DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set(), rules.STANDS_FOR
        )
        assert changed == {"opened": [], "closed": [], "seen": ["m"]}

        half = fleet_data.apply_findings(DAY, {}, {(A, "Offline")}, rules.STANDS_FOR)
        assert half["closed"] == []

        both = fleet_data.apply_findings(DAY, {}, {(A, "Offline"), (A, "Check-in overdue")}, rules.STANDS_FOR)
        assert both["closed"] == ["m"]

    def test_the_rules_and_the_other_lists_are_kept(self, tmp_path):
        self.seed(
            tmp_path,
            rules=[{"nodes": [A], "rule": "x"}],
            levels=[{"severity": "High"}],
            categories=[{"issue": "Offline"}],
        )

        fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())

        document = fleet_data.issues()
        assert document["rules"] == [{"nodes": [A], "rule": "x"}]
        assert document["levels"] and document["categories"]

    def test_nothing_to_do_writes_nothing(self, tmp_path):
        fleet_data.apply_findings(DAY, {}, {(A, "Offline")})

        assert not (tmp_path / fleet_data.ISSUES_FILE_NAME).exists()

    def test_will_not_write_over_a_file_it_cannot_read(self, tmp_path):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text("{not json")

        with pytest.raises(fleet_data.FleetDataUnreadable):
            fleet_data.apply_findings(DAY, {(A, "Offline"): Finding("Medium", "Silent.")}, set())
        assert (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text() == "{not json"
