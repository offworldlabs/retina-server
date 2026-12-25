"""Daily SQLite backup of users.db to the object store with N-day retention.

Why this exists: users.db holds all auth state — users, node ownership and
the addresses nodes were claimed with. Losing it means every user has to be
re-onboarded by hand and every node claimed again. The drive can fail, the
container can be deleted, the WAL/SHM files can desync — none of those are
recoverable from the runtime alone, so the only safe answer is an off-host
copy.

Implementation choices worth flagging:
  - SQLite's online backup API produces a self-consistent snapshot without
    copying live WAL/SHM files. Plain `cp` of users.db can miss committed WAL
    data or capture an inconsistent file while writes are in flight.
  - The snapshot is scrubbed before it leaves the host (_scrub_copy): no
    account's live location, alerts or fixed alert location goes off-host.
  - We upload to the object store under `backups/users-db/YYYY-MM-DD.db`. One key per day
    means re-running the task on the same day is idempotent (overwrites,
    same key) and the prefix lists chronologically.
  - Retention is enforced after the upload — we list all backup keys, sort
    by date in the key, and delete anything older than _RETENTION_DAYS. The
    object store is the source of truth for what counts as "still retained".
"""

import logging
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from config.constants import (
        USERS_DB_BACKUP_INTERVAL_S,
        USERS_DB_BACKUP_RETENTION_DAYS,
    )
except ImportError:  # pragma: no cover — stale-volume constants.py without these names
    # Same defensive pattern as services/tasks/track_archive.py — a stale
    # /app/backend/config/constants.py from before this PR is missing the
    # backup constants and would otherwise crash startup before the runtime
    # config migration even gets a chance to run.
    USERS_DB_BACKUP_INTERVAL_S = 86400
    USERS_DB_BACKUP_RETENTION_DAYS = 30

logger = logging.getLogger(__name__)

_BACKUP_PREFIX = "backups/users-db/"
_KEY_DATE_RE = re.compile(r"backups/users-db/(\d{4}-\d{2}-\d{2})\.db$")


def _users_db_path() -> Path:
    """Resolve users.db on the filesystem.

    Imported lazily so test suites that don't touch the auth DB don't pay
    the SQLAlchemy import cost up-front.
    """
    from core.users import DATABASE_URL

    # DATABASE_URL is "sqlite+aiosqlite:///<absolute path>"
    return Path(DATABASE_URL.split("///", 1)[1])


def _today_key() -> str:
    return f"{_BACKUP_PREFIX}{datetime.now(timezone.utc).date().isoformat()}.db"


def _scrub_copy(path: Path) -> None:
    """Take every account's whereabouts out of the backup copy at `path`.

    The copy leaves the host, so it keeps an account's alert choice (mode and
    max_distance_km) but never where the account is: live locations and alerts
    go, fixed coordinates are nulled and alerts are off. A table an older
    users.db lacks is skipped. Raises sqlite3.Error if any step fails.
    """
    from sqlalchemy import delete, update
    from sqlalchemy.dialects import sqlite

    from core.anomaly_alerts import AnomalyAlert, AnomalyAlertLocation, AnomalyAlertSetting

    scrubs = {
        AnomalyAlertLocation.__tablename__: delete(AnomalyAlertLocation),
        AnomalyAlert.__tablename__: delete(AnomalyAlert),
        AnomalyAlertSetting.__tablename__: update(AnomalyAlertSetting).values(
            enabled=False, fixed_lat=None, fixed_lon=None
        ),
    }
    dialect = sqlite.dialect()
    conn = sqlite3.connect(str(path))
    try:
        # The online backup copies the source's header, WAL mode included. A WAL
        # copy holds these writes in its -wal file until close checkpoints them,
        # and a checkpoint that cannot run fails silently; in rollback-journal
        # mode they are in the file the upload sends. SQLite answers a refused
        # change with the mode it kept.
        (mode,) = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        if mode != "delete":
            raise sqlite3.OperationalError("the backup copy kept its journal mode")
        # Deleted and rewritten rows are zeroed, not left in the page's free space.
        conn.execute("PRAGMA secure_delete=ON")
        present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table, statement in scrubs.items():
            if table in present:
                conn.execute(str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True})))
        conn.commit()
        # Rewrites the whole file, so no freed page keeps the old bytes either.
        conn.execute("VACUUM")
    finally:
        conn.close()


def run_users_db_backup() -> dict:
    """Synchronous — designed to be run inside a thread executor.

    Returns {"uploaded": str|None, "deleted": int, "skipped": str|None}.
    """
    from services.object_store import delete_keys, is_enabled, list_keys, upload_file

    stats: dict = {"uploaded": None, "deleted": 0, "skipped": None}

    if not is_enabled():
        stats["skipped"] = "object-store-disabled"
        logger.warning("users_backup: object store disabled — skipping (data has no off-host copy)")
        return stats

    db_path = _users_db_path()
    if not db_path.exists():
        stats["skipped"] = "db-missing"
        return stats

    # Atomic snapshot via the SQLite Online Backup API — safer than cp, never
    # observes a half-committed write even with WAL active, and avoids the
    # f-string SQL of `VACUUM INTO '<path>'` (the SQLite parser doesn't accept
    # bound params for that form). The temp file is created alongside users.db
    # so any later rename stays on the same filesystem.
    with tempfile.NamedTemporaryFile(
        prefix="users-backup-",
        suffix=".db",
        dir=db_path.parent,
        delete=False,
    ) as tmp:
        tmp_path = Path(tmp.name)

    try:
        src = sqlite3.connect(str(db_path))
        try:
            dst = sqlite3.connect(str(tmp_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()

        # The copy, never the live users.db: no location leaves the host.
        try:
            _scrub_copy(tmp_path)
        except sqlite3.Error as exc:
            stats["skipped"] = "scrub-failed"
            logger.warning("users_backup: could not scrub the copy (%s), not uploading it", type(exc).__name__)
            return stats

        key = _today_key()
        if not upload_file(key, str(tmp_path), content_type="application/x-sqlite3"):
            stats["skipped"] = "upload-failed"
            return stats
        stats["uploaded"] = key
        logger.info("users_backup: uploaded %s (%d bytes)", key, tmp_path.stat().st_size)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    # Retention: drop any backup older than RETENTION_DAYS based on the date
    # encoded in the key (not the object store's LastModified, which would surprise anyone
    # who manually re-uploads an old snapshot).
    cutoff_ts = datetime.now(timezone.utc).timestamp() - USERS_DB_BACKUP_RETENTION_DAYS * 86400
    expired: list[str] = []
    for k in list_keys(_BACKUP_PREFIX):
        m = _KEY_DATE_RE.match(k)
        if not m:
            continue  # unknown shape — leave it alone
        try:
            key_date = datetime.fromisoformat(m.group(1)).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if key_date.timestamp() < cutoff_ts:
            expired.append(k)

    if expired:
        stats["deleted"] = delete_keys(expired)
        logger.info("users_backup: pruned %d expired backups", stats["deleted"])

    return stats


async def users_backup_task():
    """Async wrapper — runs the backup once per USERS_DB_BACKUP_INTERVAL_S.

    Uses an explicit run-on-startup-after-delay rather than running
    immediately on boot, because main.py's lifespan already restores state
    and we don't want backup churn during a deploy.
    """
    import asyncio

    from core import state
    from services.tasks.executor import task_executor

    async with task_executor("users-backup") as run:
        while True:
            await asyncio.sleep(USERS_DB_BACKUP_INTERVAL_S)
            try:
                await run(run_users_db_backup)
                state.task_last_success["users_db_backup"] = time.time()
            except Exception:
                state.bump_task_error("users_db_backup")
                logger.exception("users_db backup failed")
