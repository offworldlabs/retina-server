"""What Mender knows about each device, for the fleet pages: services.fleet_mender,
the admin routes and the token route a sender posts to.

Made-up devices throughout. The routes are run as an administrator is served
in a deployment.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core import runtime_config, users
from core.fleet_mender import FleetMenderDevice
from core.users import ACCESS_ASSERTION_HEADER, async_session_maker
from routes import fleet_mender_sync
from services import fleet_data, fleet_mender

ASSERTION = "an-access-assertion"
AS_ADMIN = {ACCESS_ASSERTION_HEADER: ASSERTION}
NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)
READ = "2026-12-14T19:59:00Z"
TOKEN = "t" * 40
A, B, C = "ret0123abcd", "ret0a1b2c3d", "ret5e6f7a8b"


class _Access:
    def is_configured(self) -> bool:
        return True

    async def identity(self, token: str | None) -> str | None:
        return "operator@example.com" if token == ASSERTION else None


@pytest.fixture(autouse=True)
def _as_deployed(monkeypatch):
    monkeypatch.setattr(users, "AUTH_BYPASS", False)
    monkeypatch.setattr(users, "access_identity", _Access())
    monkeypatch.delenv("FLEET_MENDER_TOKEN", raising=False)

    async def empty():
        async with async_session_maker() as session:
            await session.execute(delete(FleetMenderDevice))
            await session.commit()

    asyncio.run(empty())


def device(node_id, device_id=None, **fields):
    return {"mender_device_id": device_id or f"dev-{node_id}", "node_id": node_id, "status": "accepted", **fields}


def batch(*devices, generated_at=READ, source="a-test-sender"):
    return {"generated_at": generated_at, "source": source, "devices": list(devices)}


def store(document, now=NOW):
    async def run():
        async with async_session_maker() as session:
            result = await fleet_mender.store(session, document, now)
            await session.commit()
            return result

    return asyncio.run(run())


def page(**asked):
    async def run():
        async with async_session_maker() as session:
            return await fleet_mender.page(session, **asked)

    return asyncio.run(run())


def rows():
    async def run():
        async with async_session_maker() as session:
            return {row.node_id: row for row in await session.scalars(select(FleetMenderDevice))}

    return asyncio.run(run())


FULL = device(
    A,
    created_at="2026-02-03T20:08:06.63Z",
    last_checkin_at="2026-12-14T12:40:50Z",
    inventory_updated_at="2026-12-14T12:30:00Z",
    os_version="v0.20.0",
    retina_node="retina-node-v0.4.9.0",
    artifact_name="owl-os-pi5-v0.20.0",
    device_type="pi5-v3-arm64",
    mender_client="5.1.0",
    kernel="6.12.62",
    update_poll_s=60,
    inventory_poll_s=600,
    deployments_total=25,
    deployments_failed=1,
    last_deployment={
        "name": "All devices - owl-os-pi5-v0.20.0",
        "artifact": "owl-os-pi5-v0.20.0",
        "status": "success",
        "finished_at": "2026-11-29T17:45:26Z",
    },
    last_failure={
        "name": "All devices - retina-node-v0.4.3.0",
        "artifact": "retina-node-v0.4.3.0",
        "finished_at": "2026-08-10T09:00:00Z",
        "reason": "Unexpected status code while fetching artifact",
    },
    open_deployments=[
        {"name": "All devices - retina-node-v0.4.9.0", "artifact": "retina-node-v0.4.9.0", "status": "pending"}
    ],
)


class TestStore:
    def test_a_device_is_stored_column_by_column(self):
        assert store(batch(FULL)) == {"stored": 1, "unchanged": 0, "rejected": []}
        row = rows()[A]
        assert (row.os_version, row.retina_node, row.status) == ("v0.20.0", "retina-node-v0.4.9.0", "accepted")
        assert (row.update_poll_s, row.inventory_poll_s) == (60, 600)
        assert (row.last_deployment_status, row.last_deployment_at) == (
            "success",
            datetime(2026, 11, 29, 17, 45, 26, tzinfo=UTC),
        )
        assert row.last_failure_reason == "Unexpected status code while fetching artifact"
        assert row.open_deployments == [
            {"name": "All devices - retina-node-v0.4.9.0", "artifact": "retina-node-v0.4.9.0", "status": "pending"}
        ]
        assert (row.generated_at, row.reported_at, row.source) == (
            datetime(2026, 12, 14, 19, 59, tzinfo=UTC),
            NOW,
            "a-test-sender",
        )

    def test_a_batch_changes_only_the_devices_it_names(self):
        store(batch(device(A, os_version="v1"), device(B, os_version="v1")))
        later = NOW + timedelta(hours=1)
        store(batch(device(A, os_version="v2"), generated_at="2026-12-14T20:59:00Z"), later)
        held = rows()
        assert (held[A].os_version, held[A].reported_at) == ("v2", later)
        assert (held[B].os_version, held[B].reported_at) == ("v1", NOW)

    def test_a_later_reading_replaces_every_value_and_clears_what_it_leaves_out(self):
        store(batch(FULL))
        later = device(A, os_version="v0.21.0", deployments_total=26)
        store(batch(later, generated_at="2026-12-14T20:00:00Z"))
        row = rows()[A]
        assert (row.os_version, row.retina_node, row.kernel) == ("v0.21.0", None, None)
        assert (row.deployments_total, row.deployments_failed, row.last_failure_reason, row.open_deployments) == (
            26,
            None,
            None,
            None,
        )

    def test_a_reading_that_says_nothing_of_deployments_leaves_them_as_they_were(self):
        """A sender that could not finish reading the deployments leaves them out."""
        store(batch(FULL))
        store(batch(device(A, os_version="v0.21.0"), generated_at="2026-12-14T20:00:00Z"))
        row = rows()[A]
        assert (row.os_version, row.retina_node) == ("v0.21.0", None)
        assert (row.deployments_total, row.deployments_failed, row.last_deployment_status) == (25, 1, "success")
        assert row.last_failure_reason == "Unexpected status code while fetching artifact"
        assert len(row.open_deployments or []) == 1

    def test_an_older_reading_does_not_replace_a_later_one(self):
        store(batch(device(A, os_version="v2")))
        result = store(batch(device(A, os_version="v1"), generated_at="2026-12-14T19:00:00Z"))
        assert result == {"stored": 0, "unchanged": 1, "rejected": []}
        assert rows()[A].os_version == "v2"

    def test_one_bad_device_is_named_and_the_rest_still_land(self):
        result = store(
            batch(
                device(A),
                {"node_id": B},
                device(C, update_poll_s="often"),
                device(A, os_version="again"),
                "not a device",
            )
        )
        assert result["stored"] == 1
        assert [(r["index"], r["mender_device_id"]) for r in result["rejected"]] == [
            (1, None),
            (2, f"dev-{C}"),
            (3, f"dev-{A}"),
            (4, None),
        ]
        assert result["rejected"][2]["reason"] == "repeated in the batch"
        assert list(rows()) == [A]

    def test_an_over_long_label_is_cut_not_refused(self):
        store(batch(device(A, kernel="k" * 400, os_version="  v9  ")))
        row = rows()[A]
        assert (len(row.kernel or ""), row.os_version) == (128, "v9")

    def test_keys_this_server_does_not_know_are_passed_over(self):
        assert store(batch(device(A, something_new=1)) | {"also_new": True})["stored"] == 1

    def test_a_device_with_no_node_id_is_kept(self):
        store(batch(device(None, "dev-unnamed")))
        assert rows()[None].mender_device_id == "dev-unnamed"

    @pytest.mark.parametrize(
        ("document", "reason"),
        [
            ("not a batch", "Input should be a valid dictionary"),
            ({"source": "s", "devices": []}, "generated_at: Field required"),
            (batch(generated_at="2026-12-14 19:59"), "generated_at"),
            (batch(source=""), "source"),
            ({"generated_at": READ, "source": "s", "devices": {}}, "devices"),
            (batch(generated_at="2026-12-14T20:06:00Z"), "generated_at is ahead of the server's clock"),
            (batch(*[device(None, f"d{i}") for i in range(501)]), "a batch carries at most 500 devices"),
        ],
    )
    def test_what_is_not_a_batch_is_refused_whole(self, document, reason):
        store(batch(device(A)))
        with pytest.raises(ValueError, match=reason):
            store(document)
        assert list(rows()) == [A]


class TestTwoRequestsAtOnce:
    """Two batches carrying the same new device, each read before the other wrote."""

    @staticmethod
    def _as_if_read_before_the_other_wrote(monkeypatch):
        """The device is stored; the next read for it comes back as it would
        have a moment before that."""
        store(batch(device(A, os_version="theirs")))

        async def saw_nothing(self, *args, **kwargs):
            return iter(())

        monkeypatch.setattr(AsyncSession, "scalars", saw_nothing)

    def test_the_second_is_refused_whole_and_asked_to_send_again(self, monkeypatch):
        self._as_if_read_before_the_other_wrote(monkeypatch)
        with pytest.raises(ValueError, match="send the batch again"):
            store(batch(device(A, os_version="ours"), device(B)))
        monkeypatch.undo()
        held = rows()
        assert list(held) == [A] and held[A].os_version == "theirs"

    def test_it_is_a_422_at_the_token_route_and_not_an_error(self, client, monkeypatch):
        monkeypatch.setenv("FLEET_MENDER_TOKEN", TOKEN)
        self._as_if_read_before_the_other_wrote(monkeypatch)
        refused = client.post(
            fleet_mender_sync.BATCH_PATH, json=batch(device(A)), headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert refused.status_code == 422
        assert "send the batch again" in refused.json()["detail"]


class TestPage:
    def test_it_sorts_in_the_database_with_the_unknown_last_either_way(self):
        store(
            batch(
                device(A, deployments_failed=1),
                device(B, deployments_failed=7),
                device(C),
            )
        )
        most = page(sort="deployments_failed", descending=True)
        least = page(sort="deployments_failed")
        assert [d["node_id"] for d in most["devices"]] == [B, A, C]
        assert [d["node_id"] for d in least["devices"]] == [A, B, C]
        assert (most["total"], most["reported_at"]) == (3, "2026-12-14T20:00:00Z")

    def test_a_page_is_a_slice_of_the_whole_order(self):
        store(batch(*[device(None, f"d{i:03}", deployments_total=i) for i in range(7)]))
        second = page(sort="created_at", limit=3, offset=3)
        assert [d["mender_device_id"] for d in second["devices"]] == ["d003", "d004", "d005"]
        assert second["total"] == 7

    def test_times_are_read_back_as_utc_text(self):
        store(batch(FULL))
        shown = page()["devices"][0]
        assert (shown["last_checkin_at"], shown["generated_at"]) == ("2026-12-14T12:40:50Z", "2026-12-14T19:59:00Z")

    def test_nothing_stored_is_an_empty_page(self):
        assert page() == {"total": 0, "reported_at": None, "devices": []}

    def test_a_column_that_cannot_be_sorted_by_is_refused(self):
        with pytest.raises(ValueError, match="sort must be one of"):
            page(sort="source")


class TestAdminRoutes:
    def test_an_administrator_stores_a_batch_and_reads_it_back(self, client):
        posted = client.post("/api/admin/fleet-mender", json=batch(FULL, device(B)), headers=AS_ADMIN)
        assert posted.status_code == 200
        assert posted.json()["stored"] == 2
        read = client.get("/api/admin/fleet-mender?sort=os_version&order=desc", headers=AS_ADMIN)
        assert read.status_code == 200
        assert [d["node_id"] for d in read.json()["devices"]] == [A, B]

    def test_both_need_an_administrator(self, client):
        assert client.get("/api/admin/fleet-mender").status_code in (401, 403)
        assert client.post("/api/admin/fleet-mender", json=batch(device(A))).status_code in (401, 403)
        assert rows() == {}

    def test_what_is_not_a_batch_is_a_422(self, client):
        refused = client.post("/api/admin/fleet-mender", json={"devices": []}, headers=AS_ADMIN)
        assert refused.status_code == 422
        assert client.get("/api/admin/fleet-mender?sort=source", headers=AS_ADMIN).status_code == 422
        assert client.get("/api/admin/fleet-mender?limit=501", headers=AS_ADMIN).status_code == 422


class TestTokenRoute:
    PATH = fleet_mender_sync.BATCH_PATH

    def test_the_route_does_not_exist_until_a_token_is_set(self, client, monkeypatch):
        assert client.post(self.PATH, json=batch(device(A))).status_code == 404
        monkeypatch.setenv("FLEET_MENDER_TOKEN", "too-short")
        assert (
            client.post(self.PATH, json=batch(device(A)), headers={"Authorization": "Bearer too-short"}).status_code
            == 404
        )
        assert rows() == {}

    def test_the_token_stores_a_batch(self, client, monkeypatch):
        monkeypatch.setenv("FLEET_MENDER_TOKEN", TOKEN)
        monkeypatch.setattr(fleet_mender_sync, "_now", lambda: NOW)
        posted = client.post(self.PATH, json=batch(FULL), headers={"Authorization": f"Bearer {TOKEN}"})
        assert posted.status_code == 200
        assert posted.json() == {"stored": 1, "unchanged": 0, "rejected": []}
        assert rows()[A].reported_at == NOW

    @pytest.mark.parametrize("header", [{}, {"Authorization": "Bearer " + "x" * 40}, {"Authorization": TOKEN}])
    def test_any_other_caller_is_refused(self, client, monkeypatch, header):
        monkeypatch.setenv("FLEET_MENDER_TOKEN", TOKEN)
        assert client.post(self.PATH, json=batch(device(A)), headers=header).status_code == 401
        assert rows() == {}

    def test_an_administrators_sign_in_is_not_a_token(self, client, monkeypatch):
        monkeypatch.setenv("FLEET_MENDER_TOKEN", TOKEN)
        assert client.post(self.PATH, json=batch(device(A)), headers=AS_ADMIN).status_code == 401

    def test_the_mirrors_token_does_not_open_it(self, client, monkeypatch):
        monkeypatch.setenv("FLEET_MENDER_TOKEN", TOKEN)
        monkeypatch.setenv("MENDER_SYNC_TOKEN", "m" * 40)
        refused = client.post(self.PATH, json=batch(device(A)), headers={"Authorization": "Bearer " + "m" * 40})
        assert refused.status_code == 401

    def test_a_body_that_is_not_a_batch_is_a_422_and_stores_nothing(self, client, monkeypatch):
        monkeypatch.setenv("FLEET_MENDER_TOKEN", TOKEN)
        auth = {"Authorization": f"Bearer {TOKEN}"}
        assert client.post(self.PATH, content=b"not json", headers=auth).status_code == 422
        assert client.post(self.PATH, json={"devices": []}, headers=auth).status_code == 422
        assert rows() == {}

    def test_a_body_over_the_cap_is_a_413(self, client, monkeypatch):
        monkeypatch.setenv("FLEET_MENDER_TOKEN", TOKEN)
        big = batch(device(A, kernel="k" * (fleet_mender_sync.MAX_BODY_BYTES + 1)))
        refused = client.post(self.PATH, json=big, headers={"Authorization": f"Bearer {TOKEN}"})
        assert refused.status_code == 413


class TestWithTheFleetCheck:
    """A run of the fleet check may bring its Mender reading along."""

    URL = "/api/admin/fleet-issues/sync"
    ISSUE = {"node_id": A, "issue": "Cloudflare tunnel down", "severity": "Low"}

    @pytest.fixture(autouse=True)
    def _runtime(self, monkeypatch, tmp_path):
        monkeypatch.setattr(runtime_config, "RUNTIME_DIR", tmp_path)

    def test_the_run_stores_its_devices_with_its_issues(self, client):
        run = {"date": "2026-12-14", "issues": [self.ISSUE], "mender": batch(FULL, {"node_id": B})}
        synced = client.post(self.URL, json=run, headers=AS_ADMIN)
        assert synced.status_code == 200, synced.text
        assert synced.json() == {"opened": 1, "kept": 0, "closed": 0, "left": 0, "mender": 1, "mender_rejected": 1}
        assert list(rows()) == [A]

    def test_a_run_without_devices_reads_as_it_always_has(self, client):
        synced = client.post(self.URL, json={"date": "2026-12-14", "issues": [self.ISSUE]}, headers=AS_ADMIN)
        assert synced.json() == {"opened": 1, "kept": 0, "closed": 0, "left": 0}

    def test_devices_that_are_not_a_batch_refuse_the_run_and_open_nothing(self, client):
        run = {"date": "2026-12-14", "issues": [self.ISSUE], "mender": {"devices": []}}
        assert client.post(self.URL, json=run, headers=AS_ADMIN).status_code == 422
        assert fleet_data.issues()["issues"] == []

    @pytest.mark.parametrize("body", [b"not json", b"", b"[1, 2]", b'"a run"', b"null"])
    def test_a_body_that_is_not_a_run_is_a_422_not_an_error(self, client, body):
        refused = client.post(self.URL, content=body, headers={**AS_ADMIN, "Content-Type": "application/json"})
        assert refused.status_code == 422, refused.text
        assert fleet_data.issues()["issues"] == []
        assert rows() == {}

    def test_a_run_that_is_refused_stores_no_devices(self, client):
        run = {"date": "2026-12-14", "issues": [], "mender": batch(FULL)}
        assert client.post(self.URL, json=run, headers=AS_ADMIN).status_code == 422
        assert rows() == {}
