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
from core.users import ACCESS_ASSERTION_HEADER
from services import fleet_data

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
