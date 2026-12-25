"""Tests for users.db daily backup to the object store + retention pruning."""

import sqlite3
import struct
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
from moto import mock_aws

from tests.object_store_env import FAKE_AWS_ENV, store_env


def _make_bucket(bucket: str = "retina-data"):
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=bucket)


def _seed_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO t (v) VALUES ('hello')")
    conn.commit()
    conn.close()


class _UsersBackupBase(unittest.TestCase):
    """Sets up an isolated object store bucket and a fake users.db on disk."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._db_path = Path(self._tmpdir.name) / "users.db"
        _seed_db(self._db_path)

        self.enterContext(store_env(FAKE_AWS_ENV))
        self.enterContext(mock_aws())

        # Point the backup task at our fake users.db.
        self._db_patcher = unittest.mock.patch(
            "services.tasks.users_backup._users_db_path",
            return_value=self._db_path,
        )
        self._db_patcher.start()

    def tearDown(self):
        self._db_patcher.stop()
        self._tmpdir.cleanup()


class TestUsersBackup(_UsersBackupBase):
    def test_uploads_today_backup(self):
        _make_bucket()
        from services.object_store import list_keys
        from services.tasks.users_backup import run_users_db_backup

        stats = run_users_db_backup()
        today = datetime.now(timezone.utc).date().isoformat()
        expected_key = f"backups/users-db/{today}.db"

        self.assertEqual(stats["uploaded"], expected_key)
        self.assertEqual(stats["skipped"], None)
        self.assertIn(expected_key, list_keys("backups/users-db/"))

    def test_uploaded_blob_is_a_valid_sqlite_db(self):
        """VACUUM INTO must produce a self-consistent file we can re-open."""
        _make_bucket()
        from services.object_store import download_bytes
        from services.tasks.users_backup import run_users_db_backup

        run_users_db_backup()
        today = datetime.now(timezone.utc).date().isoformat()
        blob = download_bytes(f"backups/users-db/{today}.db")
        self.assertIsNotNone(blob)

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            f.write(blob)
            restored_path = Path(f.name)
        try:
            conn = sqlite3.connect(str(restored_path))
            try:
                rows = list(conn.execute("SELECT v FROM t"))
            finally:
                conn.close()
            self.assertEqual(rows, [("hello",)])
        finally:
            restored_path.unlink(missing_ok=True)

    def test_the_uploaded_copy_carries_no_location_or_alert_and_the_live_db_keeps_them(self):
        _make_bucket()
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from core.anomaly_alerts import AnomalyAlert, AnomalyAlertLocation, AnomalyAlertObject, AnomalyAlertSetting
        from core.users import Base
        from services.object_store import download_bytes
        from services.tasks.users_backup import run_users_db_backup

        fixed, live = (-41.2345, -132.4567), (-38.7654, -127.8912)
        at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        user_id = "00000000-0000-4000-8000-000000000001"
        # The live users.db runs in WAL mode (core/users.py).
        conn = sqlite3.connect(str(self._db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        engine = create_engine(f"sqlite:///{self._db_path}")
        models = (AnomalyAlertSetting, AnomalyAlertLocation, AnomalyAlert, AnomalyAlertObject)
        Base.metadata.create_all(engine, tables=[model.__table__ for model in models])
        choice = {"enabled": True, "mode": "fixed", "max_distance_km": 12.5, "updated_at": at}
        fix = {"accuracy_m": 10.0, "observed_at": at, "received_at": at}
        sent = {
            "object_id": "ab12cd",
            "status": "sent",
            "episode_started_at": at,
            "created_at": at,
            "first_t": at,
            "last_t": at,
        }
        prediction = {"first_az_deg": 45.0, "first_el_deg": 30.0, "first_range_m": 5000.0, "path_json": "[]"}
        with Session(engine) as db, db.begin():
            db.add(AnomalyAlertSetting(user_id=user_id, fixed_lat=fixed[0], fixed_lon=fixed[1], **choice))
            db.add(AnomalyAlertLocation(user_id=user_id, session_id="s1", lat=live[0], lon=live[1], **fix))
            db.add(AnomalyAlert(id="alert-1", user_id=user_id, **sent, **prediction))
        engine.dispose()

        blob = download_bytes(run_users_db_backup()["uploaded"])
        # A rollback-journal copy: no scrubbed write is left in a -wal file the upload would not carry.
        self.assertEqual(blob[18:20], b"\x01\x01")

        for value in (*fixed, *live):
            self.assertNotIn(struct.pack(">d", value), blob)
            self.assertNotIn(str(value).encode(), blob)
        restored = Path(self._tmpdir.name) / "restored.db"
        restored.write_bytes(blob)
        read = (
            "SELECT (SELECT count(*) FROM anomaly_alert_locations), (SELECT count(*) FROM anomaly_alerts),"
            " enabled, mode, fixed_lat, fixed_lon, max_distance_km FROM anomaly_alert_settings"
        )
        for path, expected in ((restored, (0, 0, 0, "fixed", None, None)), (self._db_path, (1, 1, 1, "fixed", *fixed))):
            conn = sqlite3.connect(str(path))
            rows = conn.execute(read).fetchall()
            conn.close()
            self.assertEqual(rows, [(*expected, 12.5)])

    def test_retention_drops_old_backups(self):
        """Anything older than RETENTION_DAYS (counted from the date in the
        key, not object store LastModified) must be deleted by the same cycle.
        """
        _make_bucket()
        from services.object_store import list_keys, upload_bytes
        from services.tasks.users_backup import run_users_db_backup

        # Plant one backup well outside the retention window and one inside.
        old_date = (datetime.now(timezone.utc) - timedelta(days=120)).date().isoformat()
        recent_date = (datetime.now(timezone.utc) - timedelta(days=5)).date().isoformat()
        upload_bytes(f"backups/users-db/{old_date}.db", b"old", content_type="application/x-sqlite3")
        upload_bytes(f"backups/users-db/{recent_date}.db", b"recent", content_type="application/x-sqlite3")

        stats = run_users_db_backup()

        keys = list_keys("backups/users-db/")
        self.assertNotIn(f"backups/users-db/{old_date}.db", keys, "old backup must be pruned")
        self.assertIn(f"backups/users-db/{recent_date}.db", keys, "recent backup must survive")
        self.assertGreaterEqual(stats["deleted"], 1)

    def test_skipped_when_object_store_disabled(self):
        self.enterContext(store_env({}))
        from services.tasks.users_backup import run_users_db_backup

        stats = run_users_db_backup()

        self.assertEqual(stats["skipped"], "object-store-disabled")
        self.assertIsNone(stats["uploaded"])

    def test_skipped_when_db_missing(self):
        _make_bucket()
        self._db_path.unlink()  # delete the fake DB
        from services.tasks.users_backup import run_users_db_backup

        stats = run_users_db_backup()

        self.assertEqual(stats["skipped"], "db-missing")

    def test_idempotent_within_same_day(self):
        """Running the backup twice on the same day overwrites the same key
        and counts as one entry (no duplicates to prune)."""
        _make_bucket()
        from services.object_store import list_keys
        from services.tasks.users_backup import run_users_db_backup

        run_users_db_backup()
        run_users_db_backup()

        today = datetime.now(timezone.utc).date().isoformat()
        keys = [k for k in list_keys("backups/users-db/") if k.endswith(f"{today}.db")]
        self.assertEqual(len(keys), 1, "second run must overwrite, not duplicate")


if __name__ == "__main__":
    unittest.main()
