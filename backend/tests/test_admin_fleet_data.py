"""The fleet data notebook: GET /api/admin/fleet-data and PUT /api/admin/fleet-data/{node_id}.

What operators write down about a node, kept in one runtime file. Read and
written through the routes as an administrator is served in a deployment, as
tests/test_admin_fleet.py does, with the runtime directory moved to a
temporary one so nothing here touches a real file.
"""

import json
import time

import pytest

from core import runtime_config, users
from core.nodes import Node
from core.users import ACCESS_ASSERTION_HEADER
from services import fleet_data, node_auth

OPERATOR = "operator@example.com"
ASSERTION = "an-access-assertion"
AS_ADMIN = {ACCESS_ASSERTION_HEADER: ASSERTION}

URL = "/api/admin/fleet-data"
NODE = "ret0123abcd"


class _Access:
    """Stands in for core.users.access_identity, verifying ASSERTION as OPERATOR."""

    def is_configured(self) -> bool:
        return True

    async def identity(self, token: str | None) -> str | None:
        return OPERATOR if token == ASSERTION else None


@pytest.fixture(autouse=True)
def _as_deployed(monkeypatch, tmp_path):
    monkeypatch.setattr(users, "AUTH_BYPASS", False)
    monkeypatch.setattr(users, "access_identity", _Access())
    monkeypatch.setattr(runtime_config, "RUNTIME_DIR", tmp_path)


@pytest.fixture
def stored(tmp_path):
    """What is on disk, or None with no file."""

    def read() -> dict | None:
        path = tmp_path / fleet_data.FILE_NAME
        return json.loads(path.read_text()) if path.exists() else None

    return read


def put(client, node_id: str, body: dict):
    return client.put(f"{URL}/{node_id}", json=body, headers=AS_ADMIN)


class TestRead:
    def test_is_empty_before_anything_is_written(self, node_client, stored):
        r = node_client.get(URL, headers=AS_ADMIN)

        assert r.status_code == 200, r.text
        assert r.json() == {"nodes": {}, "types": ["Field Test", "Customer", "Lab", "External", "TBD", "Retired"]}
        # Reading makes no file.
        assert stored() is None

    def test_returns_what_was_written(self, node_client):
        put(node_client, NODE, {"system_name": "Birchwood B", "type": "Field Test"})

        entry = node_client.get(URL, headers=AS_ADMIN).json()["nodes"][NODE]

        assert entry["system_name"] == "Birchwood B"
        assert entry["type"] == "Field Test"
        assert entry["updated_by"] == OPERATOR
        assert entry["updated_at"] > 0

    def test_refuses_to_serve_a_file_it_did_not_write(self, node_client, tmp_path):
        (tmp_path / fleet_data.FILE_NAME).write_text("{not json")

        assert node_client.get(URL, headers=AS_ADMIN).status_code == 500


class TestWrite:
    def test_sets_only_the_fields_sent(self, node_client, stored):
        put(node_client, NODE, {"system_name": "Birchwood B", "owner": "Ada"})

        r = put(node_client, NODE, {"type": "Lab"})

        assert r.status_code == 200, r.text
        assert r.json()["entry"] | {"updated_at": 0} == {
            "system_name": "Birchwood B",
            "owner": "Ada",
            "type": "Lab",
            "updated_at": 0,
            "updated_by": OPERATOR,
        }
        assert set(stored()["nodes"]) == {NODE}

    def test_keeps_what_the_node_is_and_where_it_sits(self, node_client):
        body = {
            "connection": "Wi-Fi",
            "ram_gb": "4",
            "est_power_w": "7.5",
            "country": "United States",
            "state": "Vermont",
            "city": "Burlington",
        }

        entry = put(node_client, NODE, body).json()["entry"]

        assert {name: entry[name] for name in body} == body

    def test_trims_text(self, node_client):
        r = put(node_client, NODE, {"system_name": "  Birchwood B  "})

        assert r.json()["entry"]["system_name"] == "Birchwood B"

    def test_an_empty_field_is_cleared(self, node_client):
        put(node_client, NODE, {"system_name": "Birchwood B", "owner": "Ada"})

        entry = put(node_client, NODE, {"owner": ""}).json()["entry"]

        assert "owner" not in entry
        assert entry["system_name"] == "Birchwood B"

    def test_a_node_with_nothing_left_has_no_entry(self, node_client, stored):
        put(node_client, NODE, {"owner": "Ada"})

        r = put(node_client, NODE, {"owner": None})

        assert r.json() == {"node_id": NODE, "entry": None}
        assert stored() == {"nodes": {}}

    def test_one_node_leaves_another_as_it_was(self, node_client, stored):
        put(node_client, NODE, {"owner": "Ada"})
        put(node_client, "ret1a2b3c4d", {"owner": "Grace"})

        assert stored()["nodes"][NODE]["owner"] == "Ada"

    @pytest.mark.parametrize(
        "body",
        [
            {"type": "Prototype"},
            {"system_name": "x" * 121},
            {"note": "x" * 1001},
            {"node_ref": "nde0example0001"},
            {"ram_gb": "four"},
            {"est_power_w": "-3"},
            {"country": "x" * 81},
            {"owner": 7},
        ],
    )
    def test_refuses_what_it_does_not_keep(self, node_client, stored, body):
        assert put(node_client, NODE, body).status_code == 422
        assert stored() is None

    @pytest.mark.parametrize("node_id", ["..", "a b", "x" * 65, "-leading"])
    def test_refuses_an_id_that_is_not_one(self, node_client, stored, node_id):
        assert put(node_client, node_id, {"owner": "Ada"}).status_code in (404, 422)
        assert stored() is None

    def test_does_not_write_over_a_file_it_cannot_read(self, node_client, tmp_path):
        path = tmp_path / fleet_data.FILE_NAME
        path.write_text("{not json")

        assert put(node_client, NODE, {"owner": "Ada"}).status_code == 500
        assert path.read_text() == "{not json"


class TestAccess:
    def test_reading_needs_an_administrator(self, node_client):
        assert node_client.get(URL).status_code == 401

    def test_writing_needs_an_administrator(self, node_client, stored):
        assert node_client.put(f"{URL}/{NODE}", json={"owner": "Ada"}).status_code == 401
        assert stored() is None


class TestHistory:
    HISTORY = "/api/admin/fleet-history"

    def test_is_empty_before_anything_is_recorded(self, node_client):
        r = node_client.get(self.HISTORY, headers=AS_ADMIN)

        assert r.status_code == 200, r.text
        assert r.json() == {"releases": [], "days": [], "first_online": {}}

    def test_returns_the_recorded_days(self, node_client, tmp_path):
        recorded = {
            "releases": [{"date": "2026-10-24", "label": "OS 19"}],
            "days": [{"date": "2026-10-24", "nodes": {NODE: {"state": "ok", "tracks_4h": 412}}}],
            "first_online": {NODE: "2026-02-03"},
        }
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text(json.dumps(recorded))

        assert node_client.get(self.HISTORY, headers=AS_ADMIN).json() == recorded

    def test_a_file_from_before_first_online_was_kept_reads_as_having_none(self, node_client, tmp_path):
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text('{"releases": [], "days": []}')

        assert node_client.get(self.HISTORY, headers=AS_ADMIN).json()["first_online"] == {}

    @pytest.mark.parametrize(
        "content",
        [
            "{not json",
            "{}",
            '{"releases": [], "days": {}}',
            '{"releases": [], "days": [{"date": "2026-10-24"}]}',
            '{"releases": [], "days": [], "first_online": []}',
        ],
    )
    def test_refuses_to_serve_a_file_in_another_shape(self, node_client, tmp_path, content):
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text(content)

        assert node_client.get(self.HISTORY, headers=AS_ADMIN).status_code == 500

    def test_needs_an_administrator(self, node_client):
        assert node_client.get(self.HISTORY).status_code == 401


class TestIssues:
    ISSUES = "/api/admin/fleet-issues"

    def test_is_empty_before_anything_is_recorded(self, node_client):
        r = node_client.get(self.ISSUES, headers=AS_ADMIN)

        assert r.status_code == 200, r.text
        assert r.json() == {"issues": [], "rules": [], "levels": [], "categories": []}

    def test_returns_the_recorded_issues(self, node_client, tmp_path):
        recorded = {
            "issues": [
                {"node_id": NODE, "issue": "Offline", "severity": "High", "status": "Open", "occurred": "2026-10-24"}
            ]
        }
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(json.dumps(recorded))

        assert node_client.get(self.ISSUES, headers=AS_ADMIN).json() == recorded | {
            "rules": [],
            "levels": [],
            "categories": [],
        }

    def test_returns_the_rules_the_issues_were_written_under(self, node_client, tmp_path):
        rules = [
            {"rule": "Any open issue is at most Low.", "scope": "Lab systems"},
            {"rule": "Offline is Info.", "nodes": [NODE]},
        ]
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(json.dumps({"issues": [], "rules": rules}))

        assert node_client.get(self.ISSUES, headers=AS_ADMIN).json()["rules"] == rules

    def test_returns_what_each_severity_means_and_how_each_issue_is_rated(self, node_client, tmp_path):
        levels = [{"severity": "High", "meaning": "Act this week."}]
        categories = [{"issue": "Offline", "severity": "Medium", "lab": "Low", "when": "No check-in for 48 h."}]
        document = {"issues": [], "levels": levels, "categories": categories}
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(json.dumps(document))

        read = node_client.get(self.ISSUES, headers=AS_ADMIN).json()
        assert (read["levels"], read["categories"]) == (levels, categories)

    @pytest.mark.parametrize(
        "content",
        [
            "{not json",
            "{}",
            "[]",
            '{"issues": {}}',
            '{"issues": ["Offline"]}',
            '{"issues": [], "rules": "none"}',
            '{"issues": [], "categories": {}}',
        ],
    )
    def test_refuses_to_serve_a_file_in_another_shape(self, node_client, tmp_path, content):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(content)

        assert node_client.get(self.ISSUES, headers=AS_ADMIN).status_code == 500

    def test_needs_an_administrator(self, node_client):
        assert node_client.get(self.ISSUES).status_code == 401


class TestIssueEdit:
    ISSUES = "/api/admin/fleet-issues"
    ISSUE = {"id": "ret0123abcd-offline-2026-10-24", "node_id": NODE, "issue": "Offline", "severity": "High"}

    @pytest.fixture(autouse=True)
    def _recorded(self, tmp_path):
        other = {"id": "ret0123abcd-dev-build-2026-10-01", "node_id": NODE, "issue": "Dev build", "severity": "Info"}
        document = {"issues": [self.ISSUE, other], "rules": [{"rule": "Offline is Info.", "nodes": [NODE]}]}
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(json.dumps(document))

    def edit(self, node_client, body, issue_id=None, headers=AS_ADMIN):
        return node_client.put(f"{self.ISSUES}/{issue_id or self.ISSUE['id']}", json=body, headers=headers)

    def test_sets_the_follow_up_and_the_severity_and_leaves_the_rest(self, node_client):
        r = self.edit(node_client, {"follow_up": "  antenna is down, expected ", "severity": "Low"})

        assert r.status_code == 200, r.text
        issue = r.json()["issue"]
        assert issue | {"updated_at": 0} == self.ISSUE | {
            "follow_up": "antenna is down, expected",
            "severity": "Low",
            "severity_by_hand": True,
            "updated_at": 0,
            "updated_by": OPERATOR,
        }
        kept = node_client.get(self.ISSUES, headers=AS_ADMIN).json()["issues"]
        assert kept[0] == issue
        assert kept[1]["severity"] == "Info"

    def test_an_edit_keeps_the_rules(self, node_client):
        self.edit(node_client, {"severity": "Low"})

        assert node_client.get(self.ISSUES, headers=AS_ADMIN).json()["rules"] == [
            {"rule": "Offline is Info.", "nodes": [NODE]}
        ]

    def test_an_empty_follow_up_clears_it(self, node_client):
        self.edit(node_client, {"follow_up": "a note"})

        assert "follow_up" not in self.edit(node_client, {"follow_up": ""}).json()["issue"]

    @pytest.mark.parametrize(
        "body",
        [
            {"severity": "Urgent"},
            {"severity": ""},
            {"follow_up": "x" * 1001},
            {"status": "Superseded"},
            {"known": "perhaps"},
            {"issue": "Other"},
        ],
    )
    def test_refuses_what_cannot_be_set(self, node_client, body):
        assert self.edit(node_client, body).status_code == 422

    def test_closing_dates_it_today_and_opening_again_takes_the_date_away(self, node_client):
        closed = self.edit(node_client, {"status": "Closed"}).json()["issue"]

        assert closed["status"] == "Closed"
        assert closed["closed_on"] == time.strftime("%Y-%m-%d", time.gmtime())
        reopened = self.edit(node_client, {"status": "Open"}).json()["issue"]
        assert reopened["status"] == "Open"
        assert "closed_on" not in reopened

    def test_marks_an_issue_to_follow_up_which_is_still_open(self, node_client):
        self.edit(node_client, {"status": "Closed"})
        marked = self.edit(node_client, {"status": "Needs Followup"}).json()["issue"]

        assert marked["status"] == "Needs Followup"
        assert "closed_on" not in marked
        assert fleet_data.is_open(marked)

    def test_only_a_severity_set_here_is_marked_the_operators(self, node_client):
        assert "severity_by_hand" not in self.edit(node_client, {"follow_up": "a note"}).json()["issue"]
        assert self.edit(node_client, {"severity": "High"}).json()["issue"]["severity_by_hand"] is True

    def test_marks_an_issue_known_and_takes_the_mark_off(self, node_client):
        assert self.edit(node_client, {"known": True}).json()["issue"]["known"] is True
        assert "known" not in self.edit(node_client, {"known": False}).json()["issue"]

    def test_an_unknown_issue_is_not_found(self, node_client):
        assert self.edit(node_client, {"severity": "Low"}, issue_id="no-such-issue").status_code == 404

    def test_will_not_write_over_a_file_it_cannot_read(self, node_client, tmp_path):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text("{not json")

        assert self.edit(node_client, {"severity": "Low"}).status_code == 500
        assert (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text() == "{not json"

    def test_needs_an_administrator(self, node_client):
        assert self.edit(node_client, {"severity": "Low"}, headers={}).status_code == 401


class TestTypeChangeRatesTheIssuesAgain:
    """A node made a lab has its issues held to Low, the past ones too, and
    one that stops being a lab has them given back."""

    OTHER = "ret0a1b2c3d"

    def issue(self, kind, severity, node=NODE, **more):
        day = more.pop("occurred", "2026-12-01")
        return {
            "id": f"{node}-{kind}-{day}",
            "node_id": node,
            "issue": kind,
            "severity": severity,
            "status": "Open",
            "occurred": day,
        } | more

    def seed(self, tmp_path, *issues, days=None):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(
            json.dumps({"issues": list(issues), "rules": [{"rule": "kept"}]})
        )
        if days is not None:
            (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text(json.dumps({"releases": [], "days": days}))

    def on_file(self):
        return {issue["id"].split("-")[1]: issue for issue in fleet_data.issues()["issues"] if issue["node_id"] == NODE}

    def test_a_node_made_a_lab_has_its_issues_held_to_low(self, node_client, tmp_path):
        self.seed(
            tmp_path,
            self.issue("offline", "High"),
            self.issue("tunnel", "Medium", status="Closed", closed_on="2026-12-05"),
            self.issue("tuning", "Low"),
            self.issue("dev", "Info"),
            self.issue("offline", "High", node=self.OTHER),
        )

        assert put(node_client, NODE, {"type": "Lab"}).status_code == 200

        kept = self.on_file()
        assert {kind: issue["severity"] for kind, issue in kept.items()} == {
            "offline": "Low",
            "tunnel": "Low",
            "tuning": "Low",
            "dev": "Info",
        }
        assert kept["offline"]["uncapped_severity"] == "High"
        assert kept["tunnel"]["uncapped_severity"] == "Medium"
        assert "uncapped_severity" not in kept["tuning"] and "uncapped_severity" not in kept["dev"]
        # Not an operator's edit: the fleet check's next run may still rate it.
        assert "updated_by" not in kept["offline"] and "severity_by_hand" not in kept["offline"]
        document = fleet_data.issues()
        assert [i["severity"] for i in document["issues"] if i["node_id"] == self.OTHER] == ["High"]
        assert document["rules"] == [{"rule": "kept"}]

    def test_changed_back_they_are_what_they_were(self, node_client, tmp_path):
        self.seed(tmp_path, self.issue("offline", "High"), self.issue("tunnel", "Medium"), self.issue("tuning", "Low"))
        before = fleet_data.issues()["issues"]

        put(node_client, NODE, {"type": "Lab"})
        put(node_client, NODE, {"type": "Customer"})

        assert fleet_data.issues()["issues"] == before

    def test_the_daily_checks_own_rating_follows(self, node_client, tmp_path):
        self.seed(tmp_path, self.issue("offline", "Medium", auto_severity="Medium", source="server"))

        put(node_client, NODE, {"type": "Lab"})
        assert self.on_file()["offline"] | {"id": 0} == self.issue(
            "offline", "Low", auto_severity="Low", uncapped_severity="Medium", source="server"
        ) | {"id": 0}

        put(node_client, NODE, {"type": "Field Test"})
        kept = self.on_file()["offline"]
        assert (kept["severity"], kept["auto_severity"]) == ("Medium", "Medium")
        assert "uncapped_severity" not in kept

    def test_a_severity_an_operator_set_is_left_alone_both_ways(self, node_client, tmp_path):
        self.seed(
            tmp_path,
            self.issue("offline", "High", severity_by_hand=True),
            self.issue("tunnel", "High", auto_severity="Medium", source="server"),
            self.issue("tuning", "Medium"),
        )

        put(node_client, NODE, {"type": "Lab"})
        kept = self.on_file()
        assert (kept["offline"]["severity"], kept["tunnel"]["severity"], kept["tuning"]["severity"]) == (
            "High",
            "High",
            "Low",
        )

        # Rated by hand while it was a lab: that stands when it stops being one.
        node_client.put(f"/api/admin/fleet-issues/{kept['tuning']['id']}", json={"severity": "Info"}, headers=AS_ADMIN)
        put(node_client, NODE, {"type": "Customer"})
        kept = self.on_file()
        assert kept["tuning"]["severity"] == "Info"
        assert "uncapped_severity" not in kept["tuning"]

    def test_a_change_between_other_types_or_of_another_field_touches_nothing(self, node_client, tmp_path):
        self.seed(tmp_path, self.issue("offline", "High"))
        written = (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text()

        put(node_client, NODE, {"type": "Customer"})
        put(node_client, NODE, {"type": "Field Test", "owner": "Ada"})
        put(node_client, NODE, {"note": "moved"})

        assert (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text() == written

    def test_a_lab_retired_keeps_the_ratings_it_went_out_with(self, node_client, tmp_path):
        self.seed(tmp_path, self.issue("offline", "High"))

        put(node_client, NODE, {"type": "Lab"})
        put(node_client, NODE, {"type": "Retired"})
        assert self.on_file()["offline"]["severity"] == "Low"

        # Brought back as something else, it is given them back.
        put(node_client, NODE, {"type": "Customer"})
        assert self.on_file()["offline"]["severity"] == "High"

    def test_the_days_counts_move_with_the_ratings(self, node_client, tmp_path):
        counts = {"issues": 2, "issues_high": 1, "issues_medium": 1, "issues_low": 0, "issues_info": 0}
        days = [
            # Before either issue began: nothing to move.
            {
                "date": "2026-11-30",
                "nodes": {
                    NODE: {
                        "state": "ok",
                        "issues": 0,
                        "issues_high": 0,
                        "issues_medium": 0,
                        "issues_low": 0,
                        "issues_info": 0,
                    }
                },
            },
            {"date": "2026-12-02", "nodes": {NODE: {"state": "ok", "tracks": 5} | counts, self.OTHER: dict(counts)}},
            # The issues on file do not add up to this day's total: left as recorded.
            {"date": "2026-12-03", "nodes": {NODE: counts | {"issues": 3, "issues_high": 2}}},
            # The tunnel issue closed on the 5th, so one was open when the 6th ended.
            {
                "date": "2026-12-06",
                "nodes": {NODE: {"issues": 1, "issues_high": 1, "issues_medium": 0, "issues_low": 0, "issues_info": 0}},
            },
            # From the fleet check's workbook, with no count a severity.
            {"date": "2026-12-07", "nodes": {NODE: {"state": "ok", "issues": 1}}},
        ]
        self.seed(
            tmp_path,
            self.issue("offline", "High"),
            self.issue("tunnel", "Medium", status="Closed", closed_on="2026-12-05"),
            days=days,
        )

        put(node_client, NODE, {"type": "Lab"})

        kept = {day["date"]: day["nodes"] for day in fleet_data.history()["days"]}
        assert kept["2026-11-30"] == days[0]["nodes"]
        assert kept["2026-12-02"][NODE] == {
            "state": "ok",
            "tracks": 5,
            "issues": 2,
            "issues_high": 0,
            "issues_medium": 0,
            "issues_low": 2,
            "issues_info": 0,
        }
        assert kept["2026-12-02"][self.OTHER] == counts
        assert kept["2026-12-03"] == days[2]["nodes"]
        assert kept["2026-12-06"][NODE] == {
            "issues": 1,
            "issues_high": 0,
            "issues_medium": 0,
            "issues_low": 1,
            "issues_info": 0,
        }
        assert kept["2026-12-07"] == days[4]["nodes"]

        put(node_client, NODE, {"type": "Customer"})
        assert fleet_data.history()["days"] == days

    def test_the_type_is_saved_though_the_issues_cannot_be_read(self, node_client, tmp_path, stored):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text("{not json")

        assert put(node_client, NODE, {"type": "Lab"}).status_code == 200
        assert stored()["nodes"][NODE]["type"] == "Lab"
        assert (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text() == "{not json"

    def test_with_no_issues_on_file_nothing_is_written(self, node_client, tmp_path):
        assert put(node_client, NODE, {"type": "Lab"}).status_code == 200
        assert not (tmp_path / fleet_data.ISSUES_FILE_NAME).exists()
        assert not (tmp_path / fleet_data.HISTORY_FILE_NAME).exists()


class TestHistoryImport:
    URL = "/api/admin/fleet-history/import"
    SEED = {
        "releases": [{"date": "2026-11-01", "label": "OS 19"}],
        "days": [
            {"date": "2026-12-01", "nodes": {NODE: {"state": "ok", "pct_online": 99.0}}},
            {"date": "2026-12-02", "nodes": {NODE: {"state": "issue", "pct_online": 80.0, "tracks_4h": 12}}},
        ],
        "first_online": {NODE: "2026-09-01"},
    }

    def send(self, client, body=None):
        return client.post(self.URL, json=self.SEED if body is None else body, headers=AS_ADMIN)

    def test_brings_in_the_days_the_releases_and_the_first_days_online(self, node_client):
        r = self.send(node_client)

        assert r.status_code == 200, r.text
        assert r.json() == {"days_added": 2, "days_merged": 0}
        assert fleet_data.history() == self.SEED

    def test_keeps_the_days_the_server_recorded_and_sorts_the_rest_in_before_them(self, node_client):
        fleet_data.record_day("2026-12-10", {NODE: {"state": "ok"}}, "2026-12-10T19:42:15+00:00")

        self.send(node_client)

        days = fleet_data.history()["days"]
        assert [day["date"] for day in days] == ["2026-12-01", "2026-12-02", "2026-12-10"]
        assert days[-1] == {
            "date": "2026-12-10",
            "nodes": {NODE: {"state": "ok"}},
            "recorded_at": "2026-12-10T19:42:15+00:00",
        }

    def test_on_a_day_both_have_the_servers_record_stays_and_the_upload_fills_in(self, node_client):
        fleet_data.record_day("2026-12-02", {NODE: {"state": "down", "tracks": 5}})

        r = self.send(node_client)

        assert r.json() == {"days_added": 1, "days_merged": 1}
        entry = fleet_data.history()["days"][1]["nodes"][NODE]
        assert entry == {"state": "down", "tracks": 5, "pct_online": 80.0, "tracks_4h": 12}

    def test_sending_it_twice_changes_nothing_more(self, node_client):
        self.send(node_client)
        r = self.send(node_client)

        assert r.json() == {"days_added": 0, "days_merged": 2}
        assert fleet_data.history() == self.SEED

    @pytest.mark.parametrize(
        "body",
        [
            {"days": []},
            {"releases": [], "days": [{"date": "2026-12-01"}]},
            {"releases": [], "days": [{"date": "yesterday", "nodes": {}}]},
            {"releases": [], "days": [{"date": "2026-12-01", "nodes": {NODE: "ok"}}]},
            [],
        ],
    )
    def test_refuses_what_is_not_a_history_and_writes_nothing(self, node_client, tmp_path, body):
        assert self.send(node_client, body).status_code == 422
        assert not (tmp_path / fleet_data.HISTORY_FILE_NAME).exists()

    def test_will_not_write_over_a_file_it_cannot_read(self, node_client, tmp_path):
        (tmp_path / fleet_data.HISTORY_FILE_NAME).write_text("{not json")

        assert self.send(node_client).status_code == 500
        assert (tmp_path / fleet_data.HISTORY_FILE_NAME).read_text() == "{not json"

    def test_needs_an_administrator(self, node_client):
        assert node_client.post(self.URL, json=self.SEED).status_code == 401


class TestIssuesImport:
    URL = "/api/admin/fleet-issues/import"
    OFFLINE = {
        "id": "a",
        "node_id": NODE,
        "issue": "Offline",
        "severity": "Medium",
        "status": "Open",
        "occurred": "2026-10-21",
    }
    TUNNEL = {"id": "b", "node_id": NODE, "issue": "Cloudflare tunnel down", "severity": "Low", "status": "Closed"}
    SEED = {
        "issues": [OFFLINE, TUNNEL],
        "rules": [{"nodes": [NODE], "rule": "At most Low.", "max_severity": "Low"}],
        "levels": [{"severity": "High", "meaning": "Act this week."}],
        "categories": [{"issue": "Offline", "severity": "Medium"}],
    }

    def send(self, client, body=None):
        return client.post(self.URL, json=self.SEED if body is None else body, headers=AS_ADMIN)

    def test_brings_in_the_issues_and_the_lists_that_go_with_them(self, node_client):
        r = self.send(node_client)

        assert r.status_code == 200, r.text
        assert r.json() == {"added": 2, "already_there": 0, "replaced": 0}
        assert fleet_data.issues() == self.SEED

    def test_an_issue_already_on_file_keeps_its_edits(self, node_client):
        self.send(node_client)
        fleet_data.update_issue("a", {"severity": "High", "follow_up": "Asked the owner."}, OPERATOR)

        r = self.send(node_client)

        assert r.json() == {"added": 0, "already_there": 2, "replaced": 0}
        issue = fleet_data.issues()["issues"][0]
        assert (issue["severity"], issue["follow_up"]) == ("High", "Asked the owner.")

    def test_takes_the_place_of_an_issue_the_daily_check_opened_for_the_same_trouble(self, node_client):
        from services.fleet_issue_rules import Finding

        found = {
            (NODE, "Offline"): Finding("Medium", "Silent."),
            (NODE, "Tracker: no data"): Finding("Medium", "None."),
        }
        fleet_data.apply_findings("2026-12-10", found, set())

        r = self.send(node_client)

        assert r.json() == {"added": 2, "already_there": 0, "replaced": 1}
        kept = [(i["issue"], i["id"]) for i in fleet_data.issues()["issues"]]
        assert kept == [
            ("Tracker: no data", f"{NODE}-tracker-no-data-2026-12-10"),
            ("Offline", "a"),
            ("Cloudflare tunnel down", "b"),
        ]

    def test_an_upload_with_no_rules_leaves_the_ones_on_file(self, node_client):
        self.send(node_client)

        self.send(node_client, {"issues": [{"id": "c", "node_id": NODE, "issue": "Dev build"}]})

        document = fleet_data.issues()
        assert [issue["id"] for issue in document["issues"]] == ["a", "b", "c"]
        assert document["rules"] == self.SEED["rules"]

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"issues": [{"node_id": NODE, "issue": "Offline"}]},
            {"issues": [{"id": "a", "node_id": NODE, "issue": "Offline", "severity": "Severe"}]},
            {"issues": [{"id": "a", "node_id": NODE, "issue": "Offline", "status": "Parked"}]},
            {"issues": [], "rules": ["at most Low"]},
            {"issues": ["Offline"]},
        ],
    )
    def test_refuses_what_is_not_a_set_of_issues_and_writes_nothing(self, node_client, tmp_path, body):
        assert self.send(node_client, body).status_code == 422
        assert not (tmp_path / fleet_data.ISSUES_FILE_NAME).exists()

    def test_will_not_write_over_a_file_it_cannot_read(self, node_client, tmp_path):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text("{not json")

        assert self.send(node_client).status_code == 500
        assert (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text() == "{not json"

    def test_needs_an_administrator(self, node_client):
        assert node_client.post(self.URL, json=self.SEED).status_code == 401


class TestFleetCheckSync:
    """One run of the fleet check, laid over the issues on file."""

    URL = "/api/admin/fleet-issues/sync"
    DAY = "2026-12-14"
    ELSEWHERE = "ret5e6f7a8b"  # a node only the fleet check knows

    def run(self, *issues, **more):
        return {"date": self.DAY, "issues": list(issues), **more}

    def item(self, issue, node=NODE, severity="Low", **more):
        return {"node_id": node, "issue": issue, "severity": severity, **more}

    def send(self, client, body):
        return client.post(self.URL, json=body, headers=AS_ADMIN)

    def on_file(self):
        return {issue["id"]: issue for issue in fleet_data.issues()["issues"]}

    def seed(self, tmp_path, *issues, **lists):
        (tmp_path / fleet_data.ISSUES_FILE_NAME).write_text(json.dumps({"issues": list(issues)} | lists))

    @pytest.fixture
    async def heard(self, node_session):
        """NODE is one the server hears from."""
        node_session.add(Node(node_id=NODE, node_ref=node_auth.mint_node_ref()))
        await node_session.commit()

    def test_opens_what_the_run_has_and_the_file_does_not(self, node_client):
        tunnel = self.item(
            "Cloudflare tunnel down", known=True, detail="Down.", follow_up="Asked.", occurred="2026-12-01"
        )

        r = self.send(node_client, self.run(tunnel))

        assert r.status_code == 200, r.text
        assert r.json() == {"opened": 1, "kept": 0, "closed": 0, "left": 0}
        assert self.on_file() == {
            f"{NODE}-cloudflare-tunnel-down-2026-12-01": {
                "id": f"{NODE}-cloudflare-tunnel-down-2026-12-01",
                "node_id": NODE,
                "issue": "Cloudflare tunnel down",
                "status": "Open",
                "severity": "Low",
                "known": True,
                "detail": "Down.",
                "follow_up": "Asked.",
                "created": self.DAY,
                "occurred": "2026-12-01",
                "last_seen": self.DAY,
                "source": "check",
            }
        }

    def test_keeps_going_what_both_have_and_takes_the_runs_rating(self, node_client, tmp_path):
        old = {
            "id": "a",
            "node_id": NODE,
            "issue": "No name tag",
            "status": "Open",
            "severity": "Low",
            "follow_up": "Mine.",
        }
        self.seed(tmp_path, old)

        r = self.send(node_client, self.run(self.item("No name tag", severity="Info", known=True, follow_up="Theirs.")))

        assert r.json() == {"opened": 0, "kept": 1, "closed": 0, "left": 0}
        issue = self.on_file()["a"]
        assert (issue["severity"], issue["known"], issue["last_seen"]) == ("Info", True, self.DAY)
        assert issue["follow_up"] == "Mine."

    def test_an_issue_edited_on_the_page_keeps_its_severity_and_mark(self, node_client, tmp_path):
        self.seed(tmp_path, {"id": "a", "node_id": NODE, "issue": "No name tag", "status": "Open", "severity": "Low"})
        fleet_data.update_issue("a", {"severity": "High", "known": True}, OPERATOR)

        self.send(node_client, self.run(self.item("No name tag", severity="Info")))

        issue = self.on_file()["a"]
        assert (issue["severity"], issue["known"], issue["last_seen"]) == ("High", True, self.DAY)

    def test_an_issue_marked_to_follow_up_is_kept_going_and_never_closed(self, node_client, tmp_path):
        marked = {"id": "kept", "node_id": NODE, "issue": "No name tag", "status": "Needs Followup", "severity": "Low"}
        gone = {
            "id": "gone",
            "node_id": NODE,
            "issue": "Cloudflare tunnel down",
            "status": "Needs Followup",
            "severity": "Low",
        }
        self.seed(tmp_path, marked, gone)

        r = self.send(node_client, self.run(self.item("No name tag", detail="Still none.")))

        assert r.json() == {"opened": 0, "kept": 1, "closed": 0, "left": 0}
        issues = self.on_file()
        assert (issues["kept"]["status"], issues["kept"]["detail"], issues["kept"]["last_seen"]) == (
            "Needs Followup",
            "Still none.",
            self.DAY,
        )
        assert issues["gone"] == gone

    def test_a_lab_systems_issues_are_held_to_low(self, node_client, tmp_path):
        (tmp_path / fleet_data.FILE_NAME).write_text(json.dumps({"nodes": {NODE: {"type": "Lab"}}}))
        self.seed(tmp_path, {"id": "old", "node_id": NODE, "issue": "No name tag", "status": "Open", "severity": "Low"})

        self.send(
            node_client,
            self.run(
                self.item("No name tag", severity="Medium"),
                self.item("Cloudflare tunnel down", severity="High"),
                self.item("Cloudflare tunnel down", node=self.ELSEWHERE, severity="High"),
            ),
        )

        rated = {
            (i["node_id"], i["issue"]): (i["severity"], i.get("uncapped_severity")) for i in self.on_file().values()
        }
        assert rated == {
            (NODE, "No name tag"): ("Low", "Medium"),
            (NODE, "Cloudflare tunnel down"): ("Low", "High"),
            (self.ELSEWHERE, "Cloudflare tunnel down"): ("High", None),
        }

    def test_closes_what_the_run_no_longer_has(self, node_client, tmp_path):
        self.seed(
            tmp_path,
            {"id": "gone", "node_id": NODE, "issue": "Cloudflare tunnel down", "status": "Open", "severity": "Low"},
            {
                "id": "done",
                "node_id": NODE,
                "issue": "Setup wizard pending",
                "status": "Closed",
                "closed_on": "2026-11-01",
            },
        )

        r = self.send(node_client, self.run(self.item("No name tag")))

        assert r.json() == {"opened": 1, "kept": 0, "closed": 1, "left": 0}
        issues = self.on_file()
        assert (issues["gone"]["status"], issues["gone"]["closed_on"]) == ("Closed", self.DAY)
        assert issues["done"]["closed_on"] == "2026-11-01"

    async def test_what_the_server_judges_itself_is_left_alone_both_ways(self, node_client, tmp_path, heard):
        mine = {
            "id": "s",
            "node_id": NODE,
            "issue": "Tracker: no tracks",
            "status": "Open",
            "severity": "Medium",
            "source": "server",
        }
        acked = {"id": "k", "node_id": NODE, "issue": "Acknowledged: Offline", "status": "Open", "severity": "Info"}
        self.seed(tmp_path, mine, acked)

        r = self.send(node_client, self.run(self.item("Check-in overdue"), self.item("No name tag")))

        assert r.json() == {"opened": 1, "kept": 0, "closed": 0, "left": 1}
        issues = self.on_file()
        assert (issues["s"]["status"], issues["k"]["status"]) == ("Open", "Open")
        assert [i["issue"] for i in issues.values()] == ["Tracker: no tracks", "Acknowledged: Offline", "No name tag"]

    async def test_those_kinds_on_a_node_the_server_does_not_hear_from_are_the_runs(self, node_client, heard):
        r = self.send(node_client, self.run(self.item("Offline", node=self.ELSEWHERE, severity="Medium")))

        assert r.json() == {"opened": 1, "kept": 0, "closed": 0, "left": 0}

    def test_the_same_node_and_kind_twice_in_a_run_is_one_issue(self, node_client):
        r = self.send(node_client, self.run(self.item("Stale open deployment"), self.item("Stale open deployment")))

        assert r.json()["opened"] == 1 and len(self.on_file()) == 1

    def test_sending_a_run_twice_changes_nothing_more(self, node_client):
        run = self.run(self.item("No name tag"), self.item("Cloudflare tunnel down"))
        self.send(node_client, run)
        before = fleet_data.issues()

        assert self.send(node_client, run).json() == {"opened": 0, "kept": 2, "closed": 0, "left": 0}
        assert fleet_data.issues() == before

    def test_brings_the_rules_where_the_run_has_them_and_keeps_them_where_not(self, node_client):
        rules = [{"nodes": [NODE], "rule": "At most Low.", "max_severity": "Low"}]
        self.send(node_client, self.run(self.item("No name tag"), rules=rules))
        self.send(node_client, self.run(self.item("No name tag")))

        assert fleet_data.issues()["rules"] == rules

    @pytest.mark.parametrize(
        "body",
        [
            {"issues": [{"node_id": NODE, "issue": "Offline", "severity": "Low"}]},
            {"date": "today", "issues": [{"node_id": NODE, "issue": "Offline", "severity": "Low"}]},
            {"date": "2026-12-14", "issues": []},
            {"date": "2026-12-14", "issues": [{"node_id": NODE, "issue": "Offline"}]},
            {
                "date": "2026-12-14",
                "issues": [{"node_id": NODE, "issue": "Offline", "severity": "Low", "status": "Closed"}],
            },
            {"date": "2026-12-14", "issues": [{"issue": "Offline", "severity": "Low"}]},
            [],
        ],
    )
    def test_refuses_what_is_not_a_run_and_writes_nothing(self, node_client, tmp_path, body):
        self.seed(tmp_path, {"id": "a", "node_id": NODE, "issue": "No name tag", "status": "Open", "severity": "Low"})
        before = (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text()

        assert self.send(node_client, body).status_code == 422
        assert (tmp_path / fleet_data.ISSUES_FILE_NAME).read_text() == before

    def test_needs_an_administrator(self, node_client):
        assert node_client.post(self.URL, json=self.run(self.item("No name tag"))).status_code == 401
