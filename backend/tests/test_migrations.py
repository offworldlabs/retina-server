"""Migrations are exercised as a subprocess, the way a deploy runs them.

Importing Alembic in-process would share this interpreter's already-imported
`core.users`, and with it the module-level `engine` bound to whichever database
existed at import time. The subprocess gets a clean import and an explicit
RETINA_DB_PATH, which is the only way the round trip can be trusted.
"""

import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.migration_helpers import BACKEND, ROLLBACK_AHEAD_SENTINEL, _alembic

MIGRATE_PY = BACKEND.parent / "deploy" / "migrate.py"


def _migrate(db_path: Path, *, cwd: Path = BACKEND, argv: list[str] | None = None) -> subprocess.CompletedProcess:
    """deploy/migrate.py as start.sh runs it, or `argv` in its place."""
    env = os.environ | {"RETINA_ENV": "test", "RETINA_DB_PATH": str(db_path)}
    return subprocess.run(  # noqa: S603
        [sys.executable, *(argv or [str(MIGRATE_PY)])],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _alembic_tree(dest: Path) -> Path:
    """A copy of what Alembic reads from backend/: alembic.ini, migrations/, and
    core/ for env.py's database path and, for the commands that compare, the
    models. core/__init__.py imports none of its siblings, and the modules env.py
    reaches import nothing from outside core/.
    """
    shutil.copytree(BACKEND / "core", dest / "core", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(BACKEND / "migrations", dest / "migrations", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(BACKEND / "alembic.ini", dest / "alembic.ini")
    return dest


def test_migrations_have_exactly_one_head(tmp_path):
    """Two branches that each add a revision off the same parent will merge
    without a textual conflict: different files, nothing overlapping, nothing a
    review would show. What they leave behind is an Alembic tree with two
    heads, and `alembic upgrade head` refusing to choose between them.

    That refusal reads "Multiple head revisions are present", which is not the
    wording the `elif` in deploy/start.sh tolerates, so it falls through to the
    refuse-to-boot `else` below and no environment starts until the heads are
    reconciled. The rest of this file goes red too, along with conftest.py's
    node schema template and every test behind it, but those all fail on
    `returncode == 0` with Alembic's reason left on the subprocess's stdout,
    where the assertion message does not carry it. This test sits first so it
    is the first failure of the run, and it prints the colliding revisions. The
    fix is to point the later one's down_revision at the other and renumber it
    past it, which keeps the chain one line in filename order.
    """
    # `heads` is answered from migrations/versions/ through the ScriptDirectory
    # alone and never imports env.py, so nothing is created at this path.
    # _alembic requires one all the same.
    result = _alembic("heads", db_path=tmp_path / "unused.db")
    # Both streams: Alembic's `util.err` puts a clean failure, a missing
    # alembic.ini say, on stdout behind a "FAILED:" prefix, and only an
    # uncaught traceback such as a dangling down_revision reaches stderr.
    # Reporting one of the two is how the failures described above lose their
    # reason.
    assert result.returncode == 0, result.stdout + result.stderr

    heads = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(heads) == 1, result.stdout


def test_upgrade_downgrade_upgrade_round_trips(tmp_path):
    """The downgrade is run rather than assumed.

    A downgrade nobody has executed is a downgrade that does not work, and the
    cost of finding that out rises with every revision added after it.
    """
    db = tmp_path / "round_trip.db"

    up = _alembic("upgrade", "head", db_path=db)
    assert up.returncode == 0, up.stderr

    down = _alembic("downgrade", "base", db_path=db)
    assert down.returncode == 0, down.stderr

    again = _alembic("upgrade", "head", db_path=db)
    assert again.returncode == 0, again.stderr


def _schema(db_path: Path) -> dict:
    """Structure of a SQLite file, normalised for comparison.

    Compared as sets rather than as `.schema` text: SQLAlchemy and Alembic emit
    the same structure with different whitespace and constraint ordering, and a
    text diff would fail on both without a single column being wrong.
    `alembic_version` is excluded because only one side of the comparison has it.
    """
    import sqlite3

    con = sqlite3.connect(db_path)
    try:
        tables = [
            name
            for (name,) in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
            )
        ]
        out = {}
        for table in tables:
            columns = {
                (name, kind.upper(), bool(notnull), default, bool(pk))
                for name, kind, notnull, default, pk in con.execute(
                    'SELECT name, type, "notnull", dflt_value, pk FROM pragma_table_info(?)', (table,)
                )
            }
            indexes = set()
            for index_name, unique, partial in con.execute(
                'SELECT name, "unique", partial FROM pragma_index_list(?)', (table,)
            ):
                if index_name.startswith("sqlite_autoindex"):
                    continue  # the implicit index behind a UNIQUE constraint
                index_columns = tuple(
                    column
                    for (column,) in con.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index_name,))
                )
                # A partial index's WHERE is kept in its CREATE statement alone,
                # and no pragma reports it.
                where = None
                if partial:
                    (sql,) = con.execute("SELECT sql FROM sqlite_master WHERE name = ?", (index_name,)).fetchone()
                    where = " ".join(re.split(r"\sWHERE\s", sql, maxsplit=1, flags=re.IGNORECASE)[1].split())
                indexes.add((index_name, bool(unique), index_columns, where))
            foreign_keys = {
                (referenced_table, from_col, to_col, on_update, on_delete)
                for referenced_table, from_col, to_col, on_update, on_delete in con.execute(
                    'SELECT "table", "from", "to", on_update, on_delete FROM pragma_foreign_key_list(?)', (table,)
                )
            }
            # The same for a CHECK, which both sides write on a line of its own.
            (table_sql,) = con.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()
            checks = {
                " ".join(line.split()).rstrip(",")
                for line in table_sql.splitlines()
                if re.search(r"\bCHECK\s*\(", line, re.IGNORECASE)
            }
            # A trigger is kept as its CREATE statement alone, in the layout it was written in.
            triggers = {
                (name, " ".join(sql.split()))
                for name, sql in con.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?", (table,)
                )
            }
            out[table] = (columns, indexes, foreign_keys, checks, triggers)
        return out
    finally:
        con.close()


def _create_all(db_path: Path) -> subprocess.CompletedProcess:
    """Build a database from the models, the way the test suite does, for comparison."""
    env = os.environ | {
        "RETINA_ENV": "test",
        "RETINA_DB_PATH": str(db_path),
        "RETINA_SCHEMA_SOURCE": "create_all",
    }
    return subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import asyncio; import core.anomaly_alerts, core.api_access, core.fleet_mender, core.mail_outbox, core.mender_mirror, core.node_links, core.nodes, core.provider_snapshots, core.push, core.rate_counters;  # noqa: F401  registers the tables\n"
            "from core.users import create_db_and_tables; "
            "asyncio.run(create_db_and_tables())",
        ],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_migrations_produce_the_schema_create_all_produces(tmp_path):
    """Drift here passes the round trip and diverges on a fresh deploy."""
    migrated = tmp_path / "migrated.db"
    direct = tmp_path / "direct.db"

    up = _alembic("upgrade", "head", db_path=migrated)
    assert up.returncode == 0, up.stderr
    built = _create_all(direct)
    assert built.returncode == 0, built.stderr

    assert _schema(migrated) == _schema(direct)


def test_upgrading_a_pre_alembic_database_succeeds(tmp_path):
    """The state all three droplets were in before Alembic: the four baseline
    auth tables, no alembic_version, and no node tables.

    Built from 0001's own tables rather than by create_all, which builds what
    the models declare today and stops matching once a revision drops one of
    the four. Without the early return in 0001 this fails on `table user
    already exists`, and every deploy after the guard lands would refuse to boot.
    """
    import sqlite3

    db = tmp_path / "pre_existing.db"
    base = _alembic("upgrade", "0001", db_path=db)
    assert base.returncode == 0, base.stderr
    con = sqlite3.connect(db)
    try:
        con.execute("DROP TABLE alembic_version")
        con.commit()
    finally:
        con.close()

    up = _alembic("upgrade", "head", db_path=db)
    assert up.returncode == 0, up.stderr

    stamped = _alembic("current", db_path=db)
    assert stamped.returncode == 0, stamped.stderr
    assert "head" in stamped.stdout, stamped.stdout + stamped.stderr


# ── 0015: node_owners folded into node_claims ────────────────────────────────


def _at_0014_with_owners(db: Path, owners: str) -> None:
    """A database at 0014 holding three registered nodes, two claim rows and
    the given node_owners rows, as SQL values."""
    import sqlite3

    base = _alembic("upgrade", "0014", db_path=db)
    assert base.returncode == 0, base.stdout + base.stderr
    con = sqlite3.connect(db)
    try:
        con.executescript(
            "INSERT INTO nodes (node_id, node_ref) VALUES "
            "('retclaimed', 'ndeclaimed00000'), ('retassigned', 'ndeassigned0000'), ('retoffered', 'ndeoffered00000');"
            "INSERT INTO node_claims (node_id, email, verified) VALUES "
            "('retclaimed', 'ada@example.com', 1), ('retoffered', 'bob@example.com', 0);"
            f"INSERT INTO node_owners (node_id, user_id) VALUES {owners};"
        )
        con.commit()
    finally:
        con.close()


def _query(db: Path, sql: str) -> list[tuple]:
    import sqlite3

    con = sqlite3.connect(db)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_0015_folds_every_owner_into_the_claims(tmp_path):
    """An owner whose node already had a claim row gains the column on it; one
    whose node had none, an administrator's assignment, gets a row with no
    address. A claim nobody owns is left unowned."""
    db = tmp_path / "fold.db"
    _at_0014_with_owners(db, "('retclaimed', 'user-a'), ('retassigned', 'user-b')")

    up = _alembic("upgrade", "head", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr

    assert _query(db, "SELECT node_id, user_id, email, verified FROM node_claims ORDER BY node_id") == [
        ("retassigned", "user-b", None, 0),
        ("retclaimed", "user-a", "ada@example.com", 1),
        ("retoffered", None, "bob@example.com", 0),
    ]
    assert _query(db, "SELECT name FROM sqlite_master WHERE name = 'node_owners'") == []


def test_0015_refuses_an_owner_for_a_node_that_never_registered(tmp_path):
    """node_claims holds only registered nodes, and the migration connection
    does not enforce the key, so such a row would otherwise be copied in
    silently. Refused before anything changes: an ownership row is an
    authorisation fact, and a failed upgrade leaves the previous image serving."""
    db = tmp_path / "orphan.db"
    _at_0014_with_owners(db, "('retclaimed', 'user-a'), ('legacy-tcp-node', 'user-b')")

    up = _alembic("upgrade", "head", db_path=db)

    assert up.returncode != 0
    assert "legacy-tcp-node" in up.stdout + up.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0014",)]
    assert _query(db, "SELECT node_id, user_id FROM node_owners ORDER BY node_id") == [
        ("legacy-tcp-node", "user-b"),
        ("retclaimed", "user-a"),
    ]
    assert "user_id" not in {row[1] for row in _query(db, "PRAGMA table_info(node_claims)")}


def test_0015_downgrade_hands_the_owners_back(tmp_path):
    db = tmp_path / "back.db"
    _at_0014_with_owners(db, "('retclaimed', 'user-a'), ('retassigned', 'user-b')")
    up = _alembic("upgrade", "head", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr

    down = _alembic("downgrade", "0014", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr

    assert _query(db, "SELECT node_id, user_id FROM node_owners ORDER BY node_id") == [
        ("retassigned", "user-b"),
        ("retclaimed", "user-a"),
    ]
    # The row that only carried an owner goes; every claim row before 0015 had
    # an address.
    assert _query(db, "SELECT node_id, email, verified FROM node_claims ORDER BY node_id") == [
        ("retclaimed", "ada@example.com", 1),
        ("retoffered", "bob@example.com", 0),
    ]
    assert "user_id" not in {row[1] for row in _query(db, "PRAGMA table_info(node_claims)")}


def test_rollback_ahead_sentinel_matches_alembics_wording(tmp_path):
    """deploy/start.sh greps a failed deploy/migrate.py's output (Alembic's own
    `upgrade head`) for the literal substring ROLLBACK_AHEAD_SENTINEL to tell a
    tolerable rollback apart from a genuine migration failure (see the comment
    above that `elif`). Alembic controls the wording, not us, so this
    reproduces the actual scenario a rolled-back image sees: a database stamped
    ahead of the revisions its (older) migrations/versions/ directory knows
    about.

    A future Alembic release rewording the message fails this test loudly in
    CI, instead of start.sh's grep silently no longer matching in production.
    """
    db = tmp_path / "ahead.db"
    up = _alembic("upgrade", "head", db_path=db)
    assert up.returncode == 0, up.stderr

    # An "older image": the same backend tree minus the newest revision.
    old_image = _alembic_tree(tmp_path / "old_image")
    # The newest revision, found rather than named: revisions are numbered
    # 000N_*.py so the last by filename is the head. Naming one here meant that
    # adding a revision on top of it left the older one's removal orphaning every
    # revision after it, and Alembic then raised a bare KeyError on the missing
    # down_revision instead of the message this test exists to pin.
    versions = sorted((old_image / "migrations" / "versions").glob("[0-9]*.py"))
    versions[-1].unlink()

    result = _migrate(db, cwd=old_image)

    assert result.returncode != 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert ROLLBACK_AHEAD_SENTINEL in combined, combined


def test_migrate_reports_the_revision_it_reached(tmp_path):
    """start.sh's migration step: the upgrade, then the revision it left behind."""
    result = _migrate(tmp_path / "fresh.db")

    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"Database is now at:\n\w+ \(head\)$", result.stdout.strip()), result.stdout


def test_migrate_boots_when_the_revision_cannot_be_read(tmp_path):
    """The revision report is diagnostic: failing to read it is logged, not fatal."""
    unreadable = (
        "import runpy\n"
        "from alembic import command, util\n"
        "def unreadable(*args, **kwargs):\n"
        "    raise util.CommandError('database is locked')\n"
        "command.current = unreadable\n"
        f"runpy.run_path({str(MIGRATE_PY)!r}, run_name='__main__')\n"
    )
    result = _migrate(tmp_path / "fresh.db", argv=["-c", unreadable])

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Could not determine current revision (non-fatal)" in result.stdout
    assert "database is locked" in result.stdout


_APP_STACK = ("fastapi", "pydantic", "starlette")


def test_migrate_imports_nothing_of_the_app(tmp_path):
    """Alembic loads env.py and every revision for each command. Neither the
    upgrade nor the revision report needs the app's models, and with the web
    stack under them they would be most of what start.sh's migration step costs
    on every boot. A fresh database runs every revision's upgrade() as well.
    """
    probe = (
        "import runpy, sys\n"
        f"runpy.run_path({str(MIGRATE_PY)!r}, run_name='__main__')\n"
        f"print(sorted(m for m in sys.modules if m.split('.')[0] in {_APP_STACK!r}\n"
        "             or m.startswith('core.') and m != 'core.database'))\n"
    )
    result = _migrate(tmp_path / "fresh.db", argv=["-c", probe])

    assert result.returncode == 0, result.stdout + result.stderr
    loaded = result.stdout.strip().splitlines()[-1]
    assert loaded == "[]", f"env.py or a revision imports the app: {loaded}"


def test_the_commands_that_compare_with_the_models_still_load_them(tmp_path):
    """env.py imports the models for `check` and `revision --autogenerate` alone
    (its _target_metadata). Given none, both fail on Alembic's own error.

    `check` also fails on drift between the models and the revisions, which
    test_migrations_produce_the_schema_create_all_produces reports as well:
    read its output before assuming the models went missing.
    """
    db = tmp_path / "compare.db"
    up = _alembic("upgrade", "head", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr

    check = _alembic("check", db_path=db)
    assert check.returncode == 0, check.stdout + check.stderr

    # A copy, because autogenerate writes its revision into migrations/versions/.
    tree = _alembic_tree(tmp_path / "tree")
    revision = _alembic("revision", "--autogenerate", "-m", "probe", db_path=db, cwd=tree)
    assert revision.returncode == 0, revision.stdout + revision.stderr


def test_an_autogenerated_timestamp_column_is_written_as_the_type_it_stores(tmp_path):
    """Revisions import nothing from the app, so UTCDateTime must not appear in one."""
    db = tmp_path / "compare.db"
    up = _alembic("upgrade", "head", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    with sqlite3.connect(db) as connection:
        connection.execute('ALTER TABLE "user" DROP COLUMN last_seen_at')

    tree = _alembic_tree(tmp_path / "tree")
    revision = _alembic("revision", "--autogenerate", "-m", "probe", db_path=db, cwd=tree)
    assert revision.returncode == 0, revision.stdout + revision.stderr

    (written,) = (tree / "migrations" / "versions").glob("*probe*.py")
    body = written.read_text()
    assert "sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True)" in body
    assert "UTCDateTime" not in body


def test_the_models_name_constraints_as_an_upgrade_does():
    """An upgrade runs without the models, so Alembic's operations fall back to
    SQLAlchemy's default naming convention. A convention set on Base alone would
    name an unnamed constraint one way in create_all and another in a migration,
    so env.py's upgrade path needs it too."""
    from sqlalchemy import MetaData

    from core.users import Base

    assert Base.metadata.naming_convention == MetaData().naming_convention


VALID_ROLLBACK_SAFETY = {"additive", "destructive"}


def _graded_revisions() -> list[Path]:
    """Exactly the files deploy/classify-migration-gap.py grades.

    Its `_versions_at` takes every `*.py` under versions/ bar `__init__.py`, so
    the two tests below cover that set rather than the one our naming
    convention describes.
    """
    return sorted(p for p in (BACKEND / "migrations" / "versions").glob("*.py") if p.name != "__init__.py")


def test_every_migration_is_numbered_for_chain_order():
    """`_versions_at` in deploy/classify-migration-gap.py returns its listing
    `sorted()`, and the classifier then treats the last element as the head of
    the chain: `_revision_of(here[-1])` is the revision it reports the database
    as being left at, and `_revision_of(restored[-1])` is the downgrade target
    it tells an operator to run. Filename sort is chain order only while every
    revision is named `NNNN_`.

    alembic.ini sets no file_template, so `alembic revision -m "..."` writes a
    12-hex prefix, and ASCII sorts digits before letters. Such a file lands at
    the end of the listing whatever its place in the chain, and the report then
    names the wrong revision and computes the wrong downgrade target, with
    nothing about it looking wrong. file_template cannot fix this either, since
    the number is chosen per revision with `--rev-id`, so the enforcement is
    here. Failing at authoring time costs a `git mv`; the alternative is finding
    out during a production rollback.

    The declaration gate below is the other half of this: it makes such a file
    declare its safety, but says nothing about where it sorts.
    """
    versions = _graded_revisions()
    assert versions, "no revisions found under migrations/versions/"

    for path in versions:
        assert re.match(r"^\d{4}_", path.name), (
            f"{path.name} is not named NNNN_<slug>.py, so deploy/classify-migration-gap.py "
            "cannot derive chain order from the filename sort"
        )


def test_filename_order_is_chain_order():
    """The numbering test above checks each name's form, and this one that the
    numbers follow the chain. Two branches can each add a revision off the same
    head; the one landing second rechains onto the other, and a number that then
    sorts before its new parent would have the classifier report the wrong head.
    """
    from alembic.script import ScriptDirectory

    chain = [Path(script.path).name for script in ScriptDirectory(str(BACKEND / "migrations")).walk_revisions()]
    chain.reverse()
    assert chain == [path.name for path in _graded_revisions()], (
        "migrations/versions/ does not sort in chain order; renumber the revision that is out of place"
    )


def test_every_migration_declares_rollback_safety():
    """deploy/classify-migration-gap.py reads this constant out of each revision
    to decide whether a rollback across it is safe to serve, and grades a
    missing one destructive. That default is deliberately loud, but it is only
    loud at rollback time, on production, when someone is already having a bad
    day. Failing here costs a line in the revision instead.

    Both the set and the pattern are the classifier's, deliberately: a gate that
    covers less than the consumer grades is a gate with a hole in it. A revision
    named the default way slips past a `[0-9]*.py` glob, as would one written
    `rollback_safety = 'additive'` past a stricter regex, and the first anyone
    hears of either is the classifier grading it undeclared, hence destructive,
    on the next production rollback.
    """
    versions = _graded_revisions()
    assert versions, "no revisions found under migrations/versions/"

    for path in versions:
        match = re.search(r'^rollback_safety\s*=\s*["\'](\w+)["\']', path.read_text(), re.MULTILINE)
        assert match, f"{path.name} does not declare rollback_safety"
        assert match.group(1) in VALID_ROLLBACK_SAFETY, (
            f"{path.name} declares rollback_safety = {match.group(1)!r}, "
            f"expected one of {sorted(VALID_ROLLBACK_SAFETY)}"
        )


# ── 0016: polled radars ──────────────────────────────────────────────────────


def test_0016_downgrade_drops_both_polled_radar_tables(tmp_path):
    db = tmp_path / "polled.db"
    up = _alembic("upgrade", "0016", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    tables = "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'polled_radar%' ORDER BY name"
    assert _query(db, tables) == [("polled_radar_endpoint_history",), ("polled_radars",)]

    down = _alembic("downgrade", "0015", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, tables) == []


# ── 0017: the record of a polled radar's network moves ───────────────────────


def test_0017_downgrade_drops_the_network_move_columns(tmp_path):
    db = tmp_path / "moves.db"
    up = _alembic("upgrade", "0017", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    columns = "SELECT name FROM pragma_table_info('polled_radars') WHERE name LIKE '%network_move%' ORDER BY name"
    assert _query(db, columns) == [("last_network_move_at",), ("network_moves",)]

    down = _alembic("downgrade", "0016", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, columns) == []
    # SQLite rewrites the table to drop a column, so the rest of it has to
    # come back: the endpoint's unique index above all, which is what stops
    # one radar being registered twice.
    assert ("epoch",) in _query(db, "SELECT name FROM pragma_table_info('polled_radars')")
    indexes = "SELECT name, \"unique\" FROM pragma_index_list('polled_radars') ORDER BY name"
    assert ("ix_polled_radars_endpoint_key", 1) in _query(db, indexes)
    assert _query(db, "SELECT \"table\" FROM pragma_foreign_key_list('polled_radars')") == [("nodes",)]


# ── 0019: node_events ────────────────────────────────────────────────────────


def test_0019_downgrade_drops_node_events(tmp_path):
    db = tmp_path / "events.db"
    up = _alembic("upgrade", "0019", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    tables = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'node_events'"
    assert _query(db, tables) == [("node_events",)]
    # Keyed to nodes, not to polled_radars: the record outlives a registration.
    assert _query(db, "SELECT \"table\" FROM pragma_foreign_key_list('node_events')") == [("nodes",)]

    down = _alembic("downgrade", "0018", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, tables) == []


# ── 0020: dropping node_location_privacy ─────────────────────────────────────


def test_0020_logs_each_override_it_drops(tmp_path):
    """The table is the only record of which nodes an owner or admin hid or
    unhid, so the upgrade leaves each row in the boot log on its way out."""
    import sqlite3

    db = tmp_path / "privacy.db"
    up = _alembic("upgrade", "0019", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    con = sqlite3.connect(db)
    con.execute("INSERT INTO node_location_privacy (node_id, private) VALUES ('rethidden', 1), ('retshown', 0)")
    con.commit()
    con.close()

    up = _alembic("upgrade", "0020", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    assert _query(db, "SELECT name FROM sqlite_master WHERE name = 'node_location_privacy'") == []
    assert "override for 'rethidden' (private=True)" in up.stdout
    assert "override for 'retshown' (private=False)" in up.stdout


def test_0020_downgrade_recreates_the_table_empty(tmp_path):
    db = tmp_path / "privacy.db"
    up = _alembic("upgrade", "0020", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr

    down = _alembic("downgrade", "0019", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    columns = "SELECT name FROM pragma_table_info('node_location_privacy') ORDER BY cid"
    assert _query(db, columns) == [("node_id",), ("private",), ("set_by",), ("set_at",)]
    assert _query(db, "SELECT COUNT(*) FROM node_location_privacy") == [(0,)]


# ── 0021: users.last_seen_at ─────────────────────────────────────────────────


def test_0021_round_trips_an_existing_account(tmp_path):
    """An account from before the column reads as never seen, and a
    downgrade gives it back without the column."""
    import sqlite3

    db = tmp_path / "users.db"
    up = _alembic("upgrade", "0020", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    con = sqlite3.connect(db)
    con.execute(
        'INSERT INTO "user" (id, email, hashed_password, is_active, is_superuser, is_verified) '
        "VALUES ('u1', 'ada@example.com', 'x', 1, 0, 1)"
    )
    con.commit()
    con.close()

    up = _alembic("upgrade", "0021", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    assert _query(db, 'SELECT email, last_seen_at FROM "user"') == [("ada@example.com", None)]

    down = _alembic("downgrade", "0020", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT name FROM pragma_table_info('user') WHERE name = 'last_seen_at'") == []
    assert _query(db, 'SELECT email FROM "user"') == [("ada@example.com",)]
    # SQLite rewrites the table to drop a column, so the unique index that
    # keeps one account per address has to come back with it.
    assert ("ix_user_email", 1) in _query(db, "SELECT name, \"unique\" FROM pragma_index_list('user')")


# ── 0022: user_sessions and retired_legacy_tokens ────────────────────────────


def test_0022_round_trips_an_existing_account(tmp_path):
    """Both tables hang off the account and go with it, and an account from
    before them is untouched by a downgrade and an upgrade again."""
    import sqlite3

    account = "4f8e2c1a-6b3d-4e5f-9a7b-0c1d2e3f4a5b"
    db = tmp_path / "sessions.db"
    up = _alembic("upgrade", "0021", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    con = sqlite3.connect(db)
    con.execute(
        'INSERT INTO "user" (id, email, hashed_password, is_active, is_superuser, is_verified) '
        f"VALUES ('{account}', 'ada@example.com', 'x', 1, 0, 1)"
    )
    con.commit()
    con.close()

    tables = (
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('user_sessions', 'retired_legacy_tokens') ORDER BY name"
    )
    up = _alembic("upgrade", "0022", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    assert _query(db, tables) == [("retired_legacy_tokens",), ("user_sessions",)]
    foreign_keys = "SELECT \"table\", on_delete FROM pragma_foreign_key_list('{}')"
    for table in ("user_sessions", "retired_legacy_tokens"):
        assert _query(db, foreign_keys.format(table)) == [("user", "CASCADE")]
    # A session on file, so the downgrade drops a table with a row in it.
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO user_sessions (id, user_id, token_hash, created_at, last_used_at, expires_at) "
        f"VALUES ('s1', '{account}', '{'0' * 64}', '2026-10-01 12:00:00', '2026-10-01 12:00:00', '2026-10-08 12:00:00')"
    )
    con.commit()
    con.close()

    down = _alembic("downgrade", "0021", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, tables) == []
    assert _query(db, 'SELECT id, email FROM "user"') == [(account, "ada@example.com")]

    again = _alembic("upgrade", "0022", db_path=db)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, tables) == [("retired_legacy_tokens",), ("user_sessions",)]
    assert _query(db, "SELECT COUNT(*) FROM user_sessions") == [(0,)]
    assert _query(db, 'SELECT id, email FROM "user"') == [(account, "ada@example.com")]


# ── 0023: mail_outbox and rate_counters ──────────────────────────────────────


def test_0023_round_trips_the_outbox_and_the_rate_counters(tmp_path):
    db = tmp_path / "outbox.db"
    up = _alembic("upgrade", "0023", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    tables = (
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('mail_outbox', 'rate_counters') ORDER BY name"
    )
    assert _query(db, tables) == [("mail_outbox",), ("rate_counters",)]
    # The worker's due query and cancel's lookup by node each have an index.
    assert _query(db, "SELECT name FROM pragma_index_list('mail_outbox') ORDER BY name") == [
        ("ix_mail_outbox_due",),
        ("ix_mail_outbox_node_id",),
    ]
    assert _query(db, "SELECT name FROM pragma_index_info('ix_mail_outbox_due') ORDER BY seqno") == [
        ("status",),
        ("next_attempt_at",),
    ]
    # One counter per key and window.
    assert _query(db, "SELECT name FROM pragma_table_info('rate_counters') WHERE pk > 0 ORDER BY pk") == [
        ("key",),
        ("window_s",),
    ]
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO mail_outbox (kind, recipient, subject, status, attempts, created_at, next_attempt_at, "
        "expires_at) VALUES ('claim', 'ada@example.com', 's', 'queued', 0, 1.0, 1.0, 2.0)"
    )
    con.commit()
    con.close()

    down = _alembic("downgrade", "0022", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, tables) == []
    assert _query(db, "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'ix_rate_counters%'") == []
    # Its parent's tables stay.
    parents = (
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('user_sessions', 'retired_legacy_tokens') ORDER BY name"
    )
    assert _query(db, parents) == [("retired_legacy_tokens",), ("user_sessions",)]

    again = _alembic("upgrade", "0023", db_path=db)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, "SELECT COUNT(*) FROM mail_outbox") == [(0,)]
    # AUTOINCREMENT: an id is never handed out twice, even after the rows
    # holding the highest ones are purged.
    assert "AUTOINCREMENT" in _query(db, "SELECT sql FROM sqlite_master WHERE name = 'mail_outbox'")[0][0]


# ── 0024: node_labels ────────────────────────────────────────────────────────


def test_0024_round_trips_node_labels(tmp_path):
    """The label goes with its node, and a downgrade drops the table whole."""
    import sqlite3

    db = tmp_path / "labels.db"
    up = _alembic("upgrade", "0024", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    columns = "SELECT name, type, \"notnull\", pk FROM pragma_table_info('node_labels') ORDER BY cid"
    assert _query(db, columns) == [
        ("node_id", "VARCHAR(32)", 1, 1),
        ("user_id", "VARCHAR(255)", 1, 0),
        ("label", "VARCHAR(64)", 1, 0),
        ("updated_at", "DATETIME", 1, 0),
    ]
    foreign_keys = 'SELECT "table", "from", "to", on_delete FROM pragma_foreign_key_list(\'node_labels\')'
    assert _query(db, foreign_keys) == [("nodes", "node_id", "node_id", "CASCADE")]

    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("INSERT INTO nodes (node_id, node_ref) VALUES ('ret0a1b2c3d', 'nde0a1b2c3d00')")
    con.execute("INSERT INTO node_labels (node_id, user_id, label) VALUES ('ret0a1b2c3d', 'u1', 'Shed')")
    con.execute("DELETE FROM nodes WHERE node_id = 'ret0a1b2c3d'")
    con.commit()
    con.close()
    assert _query(db, "SELECT COUNT(*) FROM node_labels") == [(0,)]

    down = _alembic("downgrade", "0023", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0023",)]
    assert _query(db, "SELECT name FROM sqlite_master WHERE name = 'node_labels'") == []
    assert _query(db, "SELECT name FROM sqlite_master WHERE name = 'nodes'") == [("nodes",)]
    # Its parent's tables stay.
    assert _query(db, "SELECT name FROM sqlite_master WHERE name = 'mail_outbox'") == [("mail_outbox",)]


_ADA, _BOB = "6f1c2b9e-3d4a-4c5b-8e7f-0a1b2c3d4e5f", "0b7e9d2c-1a3f-4e6d-9c8b-7a6f5e4d3c2b"

# (node, owner, address, confirmed, updated_at, polled): one row per kind the
# backfill tells apart.
_CLAIMS = [
    # An administrator's assignment, or an owner 0015 copied in: no address.
    ("retassigned", _ADA, None, 0, "2026-09-20 10:00:00.000000", False),
    # Claimed by clicking: the owner's own address, confirmed.
    ("retclaimed", _ADA, "ada@example.com", 1, "2026-09-21 11:00:00.250000", False),
    # A polled radar an administrator registered for bob: his address, unconfirmed.
    ("retpolled", _BOB, "bob@example.com", 0, "2026-09-22 12:00:00.000000", True),
    # What 0015 leaves where it folded an assignment onto somebody else's claim.
    ("retfolded", _BOB, "grace@example.com", 1, "2026-09-01 09:00:00.000000", False),
    # The owner's own address, never confirmed, under an assignment 0015 folded.
    ("retunconfirmed", _BOB, "bob@example.com", 0, "2026-09-02 09:00:00.000000", False),
    # An administrator's Access identity, which has no account row.
    ("retaccess", "staff@example.com", None, 0, "2026-09-23 13:00:00.000000", False),
    # Offered, never owned.
    ("retoffered", None, "eve@example.com", 0, "2026-09-24 14:00:00.000000", False),
]


def _at_0023_with_claims(db: Path) -> None:
    import sqlite3

    up = _alembic("upgrade", "0023", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    con = sqlite3.connect(db)
    try:
        con.executemany(
            'INSERT INTO "user" (id, email, hashed_password, is_active, is_superuser, is_verified) '
            "VALUES (?, ?, 'x', 1, 0, 1)",
            [(_ADA, "ada@example.com"), (_BOB, "bob@example.com")],
        )
        for node_id, owner, email, confirmed, updated_at, polled in _CLAIMS:
            con.execute("INSERT INTO nodes (node_id, node_ref) VALUES (?, ?)", (node_id, f"nde{node_id[3:]}"))
            con.execute(
                "INSERT INTO node_claims (node_id, user_id, email, verified, undeliverable, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (node_id, owner, email, confirmed, updated_at),
            )
            if polled:
                con.execute(
                    "INSERT INTO polled_radars (node_id, endpoint_raw, scheme, host, port, endpoint_key, "
                    "config_fingerprint, probe_passed_at, endpoint_changed_at) VALUES "
                    "(?, 'http://radar.example.com:3000/', 'http', 'radar.example.com', 3000, "
                    "'radar.example.com:3000', 'f', ?, ?)",
                    (node_id, updated_at, updated_at),
                )
        con.commit()
    finally:
        con.close()


def test_0024_backfills_when_each_owner_took_their_node(tmp_path):
    """Never earlier than the true start: the row's updated_at where every
    write of the owner since 0015 stamped it, and the migration's own time
    where 0015 may have folded an assignment onto an older row."""
    from datetime import UTC, datetime

    db = tmp_path / "tenure.db"
    _at_0023_with_claims(db)
    before = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
    up = _alembic("upgrade", "0024", db_path=db)
    after = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
    assert up.returncode == 0, up.stdout + up.stderr

    columns = "SELECT name, type, \"notnull\" FROM pragma_table_info('node_claims') WHERE name LIKE 'owned_since%'"
    assert _query(db, columns) == [("owned_since", "DATETIME", 0), ("owned_since_user_id", "VARCHAR(255)", 0)]
    tenure = "SELECT node_id, owned_since, owned_since_user_id FROM node_claims"
    rows = {node_id: (since, since_for) for node_id, since, since_for in _query(db, tenure)}
    updated = {node_id: updated_at for node_id, _, _, _, updated_at, _ in _CLAIMS}
    for node_id in ("retassigned", "retclaimed", "retpolled", "retaccess"):
        owner = next(claim[1] for claim in _CLAIMS if claim[0] == node_id)
        assert rows[node_id] == (updated[node_id], owner), node_id
    for node_id in ("retfolded", "retunconfirmed"):
        since, since_for = rows[node_id]
        assert before <= since <= after, (node_id, since)
        assert since_for == _BOB
        assert f"[0024] {node_id!r}: no record of when its owner took it" in up.stdout
    assert rows["retoffered"] == (None, None)
    assert up.stdout.count("[0024]") == 2


def test_0024_downgrade_keeps_every_claim_as_it_was(tmp_path):
    db = tmp_path / "tenure.db"
    _at_0023_with_claims(db)
    claims = "SELECT node_id, user_id, email, verified, undeliverable, updated_at FROM node_claims ORDER BY node_id"
    seeded = _query(db, claims)
    assert len(seeded) == len(_CLAIMS)

    up = _alembic("upgrade", "0024", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    down = _alembic("downgrade", "0023", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0023",)]

    assert _query(db, "SELECT name FROM pragma_table_info('node_claims') WHERE name LIKE 'owned_since%'") == []
    assert _query(db, claims) == seeded
    # SQLite rewrites the table to drop the columns, so its index and its key
    # to nodes have to come back with it.
    assert ("ix_node_claims_user_id", 0) in _query(db, "SELECT name, \"unique\" FROM pragma_index_list('node_claims')")
    foreign_keys = 'SELECT "table", "from", "to" FROM pragma_foreign_key_list(\'node_claims\')'
    assert _query(db, foreign_keys) == [("nodes", "node_id", "node_id")]

    again = _alembic("upgrade", "0024", db_path=db)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, claims) == seeded


# ── 0025: retired_addresses and pending_address_changes ──────────────────────


def test_0025_round_trips_the_account_address_tables(tmp_path):
    """Both tables hang off the account and go with it. An address is retired
    to one account at most, and an account has one change waiting at most. A
    downgrade drops both whole and leaves the account."""
    account = "4f8e2c1a-6b3d-4e5f-9a7b-0c1d2e3f4a5b"
    db = tmp_path / "addresses.db"
    up = _alembic("upgrade", "0025", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    columns = "SELECT name, type, \"notnull\", pk FROM pragma_table_info('{}') ORDER BY cid"
    assert _query(db, columns.format("retired_addresses")) == [
        ("email", "VARCHAR(320)", 1, 1),
        ("user_id", "CHAR(36)", 1, 0),
        ("retired_at", "DATETIME", 1, 0),
    ]
    assert _query(db, columns.format("pending_address_changes")) == [
        ("user_id", "CHAR(36)", 1, 1),
        ("email", "VARCHAR(320)", 1, 0),
        ("handle", "VARCHAR(64)", 1, 0),
        ("created_at", "FLOAT", 1, 0),
        ("expires_at", "FLOAT", 1, 0),
    ]
    foreign_keys = 'SELECT "table", "from", "to", on_delete FROM pragma_foreign_key_list(\'{}\')'
    for table in ("retired_addresses", "pending_address_changes"):
        assert _query(db, foreign_keys.format(table)) == [("user", "user_id", "id", "CASCADE")]
    indexes = "SELECT name, \"unique\" FROM pragma_index_list('{}') WHERE origin = 'c'"
    assert _query(db, indexes.format("retired_addresses")) == [("ix_retired_addresses_user_id", 0)]
    assert _query(db, indexes.format("pending_address_changes")) == [("ix_pending_address_changes_handle", 1)]

    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    con.execute(
        'INSERT INTO "user" (id, email, hashed_password, is_active, is_superuser, is_verified) '
        f"VALUES ('{account}', 'ada.new@example.com', 'x', 1, 0, 1)"
    )
    con.execute(
        "INSERT INTO retired_addresses (email, user_id, retired_at) "
        f"VALUES ('ada@example.com', '{account}', '2026-10-15 12:00:00')"
    )
    con.execute(
        "INSERT INTO pending_address_changes (user_id, email, handle, created_at, expires_at) "
        f"VALUES ('{account}', 'ada.next@example.com', '{'a' * 64}', 1.0, 901.0)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO retired_addresses (email, user_id, retired_at) "
            f"VALUES ('ada@example.com', '{account}', '2026-10-15 12:00:00')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO pending_address_changes (user_id, email, handle, created_at, expires_at) "
            f"VALUES ('{account}', 'other@example.com', '{'b' * 64}', 1.0, 901.0)"
        )
    con.commit()
    con.execute(f"DELETE FROM \"user\" WHERE id = '{account}'")
    con.commit()
    con.close()
    for table in ("retired_addresses", "pending_address_changes"):
        assert _query(db, f"SELECT COUNT(*) FROM {table}") == [(0,)]

    con = sqlite3.connect(db)
    con.execute(
        'INSERT INTO "user" (id, email, hashed_password, is_active, is_superuser, is_verified) '
        f"VALUES ('{account}', 'ada.new@example.com', 'x', 1, 0, 1)"
    )
    con.execute(
        "INSERT INTO retired_addresses (email, user_id, retired_at) "
        f"VALUES ('ada@example.com', '{account}', '2026-10-15 12:00:00')"
    )
    con.commit()
    con.close()
    tables = (
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('retired_addresses', 'pending_address_changes') ORDER BY name"
    )

    down = _alembic("downgrade", "0024", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0024",)]
    assert _query(db, tables) == []
    assert _query(db, 'SELECT id, email FROM "user"') == [(account, "ada.new@example.com")]
    # Its parent's tables stay.
    assert _query(db, "SELECT name FROM sqlite_master WHERE name = 'node_labels'") == [("node_labels",)]

    again = _alembic("upgrade", "0025", db_path=db)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, tables) == [("pending_address_changes",), ("retired_addresses",)]
    assert _query(db, "SELECT COUNT(*) FROM retired_addresses") == [(0,)]


def test_0025_adds_node_claims_declined_and_its_downgrade_keeps_every_claim(tmp_path):
    """Every claim on file reads as not declined, and so does one written by
    code that does not name the column, as an image from before 0025 writes
    them after a rollback. A downgrade drops the column and nothing else."""
    db = tmp_path / "declined.db"
    _at_0023_with_claims(db)
    up = _alembic("upgrade", "0024", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    claims = (
        "SELECT node_id, user_id, email, verified, undeliverable, updated_at, owned_since, owned_since_user_id "
        "FROM node_claims ORDER BY node_id"
    )
    seeded = _query(db, claims)
    assert len(seeded) == len(_CLAIMS)

    up = _alembic("upgrade", "0025", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    column = "SELECT type, \"notnull\", dflt_value FROM pragma_table_info('node_claims') WHERE name = 'declined'"
    assert _query(db, column) == [("BOOLEAN", 1, "'0'")]
    assert _query(db, "SELECT DISTINCT declined FROM node_claims") == [(0,)]
    assert _query(db, claims) == seeded

    con = sqlite3.connect(db)
    con.execute("UPDATE node_claims SET declined = 1 WHERE node_id = 'retoffered'")
    con.execute("INSERT INTO nodes (node_id, node_ref) VALUES ('retlater', 'ndelater')")
    con.execute(
        "INSERT INTO node_claims (node_id, email, verified, undeliverable) VALUES ('retlater', 'eve@example.com', 0, 0)"
    )
    con.commit()
    con.close()
    assert _query(db, "SELECT node_id, declined FROM node_claims WHERE node_id IN ('retlater', 'retoffered')") == [
        ("retlater", 0),
        ("retoffered", 1),
    ]
    written = _query(db, claims)

    down = _alembic("downgrade", "0024", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0024",)]
    assert _query(db, "SELECT name FROM pragma_table_info('node_claims') WHERE name = 'declined'") == []
    assert _query(db, claims) == written
    # SQLite rewrites the table to drop the column, so its index and its key
    # to nodes have to come back with it.
    assert ("ix_node_claims_user_id", 0) in _query(db, "SELECT name, \"unique\" FROM pragma_index_list('node_claims')")
    foreign_keys = 'SELECT "table", "from", "to" FROM pragma_foreign_key_list(\'node_claims\')'
    assert _query(db, foreign_keys) == [("nodes", "node_id", "node_id")]

    again = _alembic("upgrade", "0025", db_path=db)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, "SELECT DISTINCT declined FROM node_claims") == [(0,)]
    assert _query(db, claims) == written


# ── 0026: owner ids in the account's own spelling ────────────────────────────

# (node, owner, owned_since_user_id): one row per case the rewrite tells apart.
_OWNER_IDS = [
    # Upper case and undashed, as the admin route stored a spelling it was sent.
    ("retlegacy", _ADA.replace("-", "").upper(), _ADA.replace("-", "").upper()),
    # Braced, from a client that held the id that way.
    ("retbraced", f"{{{_ADA}}}", f"{{{_ADA}}}"),
    # Already the account's own, and left alone.
    ("retown", _ADA, _ADA),
    # Moved to Ada by code that does not know owned_since_user_id, which still
    # names Bob, in a spelling of its own.
    ("retmoved", _ADA, _BOB.upper()),
    # Not a UUID in any spelling: an Access identity from before those were.
    ("retaccess", "staff@example.com", "staff@example.com"),
    # Offered, never owned.
    ("retoffered", None, None),
]

_OWNERS = "SELECT node_id, user_id, owned_since_user_id FROM node_claims ORDER BY node_id"
_THE_REST = "SELECT node_id, email, verified, undeliverable, declined, updated_at, owned_since FROM node_claims ORDER BY node_id"


def _at_0025_with_owner_ids(db: Path) -> None:
    up = _alembic("upgrade", "0025", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    con = sqlite3.connect(db)
    try:
        con.executemany(
            'INSERT INTO "user" (id, email, hashed_password, is_active, is_superuser, is_verified) '
            "VALUES (?, ?, 'x', 1, 0, 1)",
            [(_ADA, "ada@example.com"), (_BOB, "bob@example.com")],
        )
        for node_id, owner, since_for in _OWNER_IDS:
            con.execute("INSERT INTO nodes (node_id, node_ref) VALUES (?, ?)", (node_id, f"nde{node_id[3:]}"))
            con.execute(
                "INSERT INTO node_claims (node_id, user_id, email, verified, undeliverable, declined, updated_at, "
                "owned_since, owned_since_user_id) VALUES (?, ?, ?, ?, 0, 0, '2026-09-20 10:00:00.000000', ?, ?)",
                (
                    node_id,
                    owner,
                    "eve@example.com" if owner is None else "ada@example.com",
                    0 if owner is None else 1,
                    None if owner is None else "2026-09-01 09:00:00.000000",
                    since_for,
                ),
            )
        con.commit()
    finally:
        con.close()


def test_0026_puts_every_owner_id_in_the_accounts_own_spelling(tmp_path):
    """Every owner id that is a UUID in another spelling becomes the account's
    own, owned_since_user_id with it, and nothing else on the claim moves. One
    that is not a UUID is left as it is, and both are counted in the boot log."""
    db = tmp_path / "owners.db"
    _at_0025_with_owner_ids(db)
    rest = _query(db, _THE_REST)

    up = _alembic("upgrade", "0026", db_path=db)

    assert up.returncode == 0, up.stdout + up.stderr
    assert _query(db, _OWNERS) == [
        ("retaccess", "staff@example.com", "staff@example.com"),
        ("retbraced", _ADA, _ADA),
        ("retlegacy", _ADA, _ADA),
        ("retmoved", _ADA, _BOB),
        ("retoffered", None, None),
        ("retown", _ADA, _ADA),
    ]
    assert _query(db, _THE_REST) == rest
    logged = [line for line in up.stdout.splitlines() if line.startswith("[0026]")]
    assert logged == [
        "[0026] 3 claim(s) had an owner id in another spelling, now the account's own",
        "[0026] 2 owner id(s) are not UUIDs and were left as they were, on 'retaccess'",
    ]


def test_0026_downgrade_changes_nothing_and_the_upgrade_runs_again(tmp_path):
    """The downgrade puts no old spelling back, and a second upgrade finds
    nothing left to rewrite."""
    db = tmp_path / "owners.db"
    _at_0025_with_owner_ids(db)
    up = _alembic("upgrade", "0026", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    upgraded = _query(db, "SELECT * FROM node_claims ORDER BY node_id")

    down = _alembic("downgrade", "0025", db_path=db)

    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0025",)]
    assert _query(db, "SELECT * FROM node_claims ORDER BY node_id") == upgraded

    again = _alembic("upgrade", "0026", db_path=db)

    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, "SELECT * FROM node_claims ORDER BY node_id") == upgraded
    assert "had an owner id in another spelling" not in again.stdout


# ── 0027: the Mender mirror ──────────────────────────────────────────────────

_MIRROR_TABLES = (
    "SELECT name FROM sqlite_master WHERE type = 'table' "
    "AND name IN ('mender_devices', 'mender_sync_state') ORDER BY name"
)
_MIRROR_INDEX = "ux_mender_devices_present_node_id"
_ADD_DEVICE = (
    "INSERT INTO mender_devices (mender_device_id, node_id, auth_status, last_confirmed_at, present) "
    "VALUES (?, ?, 'accepted', '2026-10-16 14:02:11.000000', ?)"
)
_ADD_FLAGGED_DEVICE = (
    "INSERT INTO mender_devices (mender_device_id, node_id, auth_status, last_confirmed_at, present, snapshot_issue) "
    "VALUES (?, ?, 'accepted', '2026-10-16 14:02:11.000000', 1, ?)"
)
_MIRROR_INDEX_WHERE = "WHERE present = 1 AND snapshot_issue IS NULL"
_ADD_SYNC_STATE = (
    "INSERT INTO mender_sync_state (id, last_snapshot_at, generated_at, device_count, source) "
    "VALUES (?, '2026-10-16 14:02:12.000000', '2026-10-16 14:02:11.000000', 0, 'mender-auto-accept@central')"
)


def _the_mirror_index(db: Path) -> tuple[list[tuple], list[tuple], str | None]:
    """Its entry in the index list, its columns, and the statement that made it."""
    listed = _query(db, "SELECT name, \"unique\", partial FROM pragma_index_list('mender_devices') WHERE origin = 'c'")
    columns = _query(db, f"SELECT name FROM pragma_index_info('{_MIRROR_INDEX}') ORDER BY seqno")
    made = _query(db, f"SELECT sql FROM sqlite_master WHERE type = 'index' AND name = '{_MIRROR_INDEX}'")
    return listed, columns, made[0][0] if made else None


def test_0027_creates_the_mirror_and_its_rules(tmp_path):
    """One clean present device per node_id, any number kept absent, none for a
    device without one; and a single sync state row."""
    db = tmp_path / "mirror.db"
    up = _alembic("upgrade", "0027", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    assert _query(db, _MIRROR_TABLES) == [("mender_devices",), ("mender_sync_state",)]
    columns = "SELECT name, type, \"notnull\", dflt_value, pk FROM pragma_table_info('{}') ORDER BY cid"
    assert _query(db, columns.format("mender_devices")) == [
        ("mender_device_id", "VARCHAR(64)", 1, None, 1),
        ("node_id", "VARCHAR(64)", 0, None, 0),
        ("auth_status", "VARCHAR(32)", 1, None, 0),
        ("auth_set_id", "VARCHAR(64)", 0, None, 0),
        ("auth_set_pubkey", "TEXT", 0, None, 0),
        ("auth_set_fingerprint", "VARCHAR(64)", 0, None, 0),
        ("auth_set_changed_at", "DATETIME", 0, None, 0),
        ("accepted_at", "DATETIME", 0, None, 0),
        ("last_confirmed_at", "DATETIME", 1, None, 0),
        ("device_type", "VARCHAR(128)", 0, None, 0),
        ("artifact_name", "VARCHAR(256)", 0, None, 0),
        ("inventory_updated_at", "DATETIME", 0, None, 0),
        ("present", "BOOLEAN", 1, "'1'", 0),
        ("snapshot_issue", "VARCHAR(128)", 0, None, 0),
    ]
    assert _query(db, columns.format("mender_sync_state")) == [
        ("id", "INTEGER", 1, None, 1),
        ("last_snapshot_at", "DATETIME", 1, None, 0),
        ("generated_at", "DATETIME", 1, None, 0),
        ("device_count", "INTEGER", 1, None, 0),
        ("source", "VARCHAR(128)", 1, None, 0),
    ]
    listed, indexed, made = _the_mirror_index(db)
    assert listed == [(_MIRROR_INDEX, 1, 1)]
    assert indexed == [("node_id",)]
    assert made is not None
    assert made.endswith(_MIRROR_INDEX_WHERE), made
    # Nothing ties the mirror to the registry.
    for table in ("mender_devices", "mender_sync_state"):
        assert _query(db, f"SELECT * FROM pragma_foreign_key_list('{table}')") == []

    con = sqlite3.connect(db)
    try:
        # present left to its default, which the index counts.
        con.execute(
            "INSERT INTO mender_devices (mender_device_id, node_id, auth_status, last_confirmed_at) "
            "VALUES ('dev-a', 'ret1a2b3c4d', 'accepted', '2026-10-16 14:02:11.000000')"
        )
        assert con.execute("SELECT present FROM mender_devices WHERE mender_device_id = 'dev-a'").fetchall() == [(1,)]
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed: mender_devices.node_id"):
            con.execute(_ADD_DEVICE, ("dev-b", "ret1a2b3c4d", 1))
        # A device kept after it left the fleet, beside the one now present.
        con.execute(_ADD_DEVICE, ("dev-b", "ret1a2b3c4d", 0))
        con.execute(_ADD_DEVICE, ("dev-c", "ret1a2b3c4d", 0))
        # Coming back while another device holds the node_id is refused too.
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed: mender_devices.node_id"):
            con.execute("UPDATE mender_devices SET present = 1 WHERE mender_device_id = 'dev-b'")
        # Devices without the identity key never collide.
        con.execute(_ADD_DEVICE, ("dev-d", None, 1))
        con.execute(_ADD_DEVICE, ("dev-e", None, 1))

        con.execute(_ADD_SYNC_STATE, (1,))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed: ck_mender_sync_state_single_row"):
            con.execute(_ADD_SYNC_STATE, (2,))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed: mender_sync_state.id"):
            con.execute(_ADD_SYNC_STATE, (1,))
        con.commit()
    finally:
        con.close()
    assert _query(db, "SELECT mender_device_id, node_id, present FROM mender_devices ORDER BY mender_device_id") == [
        ("dev-a", "ret1a2b3c4d", 1),
        ("dev-b", "ret1a2b3c4d", 0),
        ("dev-c", "ret1a2b3c4d", 0),
        ("dev-d", None, 1),
        ("dev-e", None, 1),
    ]
    assert _query(db, "SELECT id FROM mender_sync_state") == [(1,)]


def test_0027_a_device_with_a_snapshot_issue_shares_its_node_id(tmp_path):
    """A node_id sent by two devices, or a field too long to store, refuses
    that node alone: the rows are kept with their issue and the index skips
    them. Two clean present rows still collide."""
    db = tmp_path / "mirror.db"
    up = _alembic("upgrade", "0027", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr

    con = sqlite3.connect(db)
    try:
        # Clean, then flagged.
        con.execute(_ADD_DEVICE, ("dev-a", "ret1a2b3c4d", 1))
        con.execute(_ADD_FLAGGED_DEVICE, ("dev-b", "ret1a2b3c4d", "node_id also sent by dev-a"))
        # Flagged, then clean.
        con.execute(_ADD_FLAGGED_DEVICE, ("dev-c", "ret2b3c4d5e", "node_id also sent by dev-d"))
        con.execute(_ADD_DEVICE, ("dev-d", "ret2b3c4d5e", 1))
        # Both flagged.
        con.execute(_ADD_FLAGGED_DEVICE, ("dev-e", "ret3a4b5c6d", "node_id also sent by dev-f"))
        con.execute(_ADD_FLAGGED_DEVICE, ("dev-f", "ret3a4b5c6d", "node_id also sent by dev-e"))
        # Both clean.
        con.execute(_ADD_DEVICE, ("dev-g", "ret0a1b2c3d", 1))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed: mender_devices.node_id"):
            con.execute(_ADD_DEVICE, ("dev-h", "ret0a1b2c3d", 1))
        # Clearing an issue while a clean row holds the node_id is refused too.
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed: mender_devices.node_id"):
            con.execute("UPDATE mender_devices SET snapshot_issue = NULL WHERE mender_device_id = 'dev-b'")
        con.commit()
    finally:
        con.close()
    assert _query(db, "SELECT mender_device_id, node_id, snapshot_issue FROM mender_devices ORDER BY 1") == [
        ("dev-a", "ret1a2b3c4d", None),
        ("dev-b", "ret1a2b3c4d", "node_id also sent by dev-a"),
        ("dev-c", "ret2b3c4d5e", "node_id also sent by dev-d"),
        ("dev-d", "ret2b3c4d5e", None),
        ("dev-e", "ret3a4b5c6d", "node_id also sent by dev-f"),
        ("dev-f", "ret3a4b5c6d", "node_id also sent by dev-e"),
        ("dev-g", "ret0a1b2c3d", None),
    ]


def test_0027_downgrade_drops_the_mirror_and_the_upgrade_runs_again(tmp_path):
    db = tmp_path / "mirror.db"
    up = _alembic("upgrade", "0027", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    con = sqlite3.connect(db)
    try:
        con.execute(_ADD_DEVICE, ("dev-a", "ret1a2b3c4d", 1))
        con.execute(_ADD_SYNC_STATE, (1,))
        con.commit()
    finally:
        con.close()

    down = _alembic("downgrade", "0026", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0026",)]
    assert _query(db, _MIRROR_TABLES) == []
    assert _query(db, f"SELECT name FROM sqlite_master WHERE name = '{_MIRROR_INDEX}'") == []
    # Its parent's tables stay.
    assert _query(db, "SELECT name FROM sqlite_master WHERE name IN ('nodes', 'node_claims') ORDER BY name") == [
        ("node_claims",),
        ("nodes",),
    ]

    again = _alembic("upgrade", "0027", db_path=db)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, _MIRROR_TABLES) == [("mender_devices",), ("mender_sync_state",)]
    for table in ("mender_devices", "mender_sync_state"):
        assert _query(db, f"SELECT COUNT(*) FROM {table}") == [(0,)]
    listed, indexed, made = _the_mirror_index(db)
    assert listed == [(_MIRROR_INDEX, 1, 1)]
    assert indexed == [("node_id",)]
    assert made is not None
    assert made.endswith(_MIRROR_INDEX_WHERE), made


# ── 0028: an owner's start follows the owner ─────────────────────────────────


def test_0028_drops_each_start_written_for_another_owner_and_keeps_the_owners(tmp_path):
    """retmoved's start names Bob while Ada owns it. Nothing reads it, but it
    would be Bob's again once the node went back to him. A start written for
    the owner on file stays. The downgrade drops the trigger and nothing else."""
    db = tmp_path / "owners.db"
    _at_0025_with_owner_ids(db)
    starts = "SELECT node_id, user_id, owned_since_user_id, owned_since FROM node_claims ORDER BY node_id"
    up = _alembic("upgrade", "0027", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    assert ("retmoved", _ADA, _BOB, "2026-09-01 09:00:00.000000") in _query(db, starts)

    up = _alembic("upgrade", "0028", db_path=db)

    assert up.returncode == 0, up.stdout + up.stderr
    upgraded = _query(db, starts)
    assert upgraded == [
        ("retaccess", "staff@example.com", "staff@example.com", "2026-09-01 09:00:00.000000"),
        ("retbraced", _ADA, _ADA, "2026-09-01 09:00:00.000000"),
        ("retlegacy", _ADA, _ADA, "2026-09-01 09:00:00.000000"),
        ("retmoved", _ADA, None, None),
        ("retoffered", None, None, None),
        ("retown", _ADA, _ADA, "2026-09-01 09:00:00.000000"),
    ]
    assert [line for line in up.stdout.splitlines() if line.startswith("[0028]")] == [
        "[0028] 1 claim(s) had a start written for somebody other than their owner, now dropped"
    ]
    triggers = "SELECT name FROM sqlite_master WHERE type = 'trigger'"
    assert _query(db, triggers) == [("tr_node_claims_owner_start_follows_owner",)]

    down = _alembic("downgrade", "0027", db_path=db)

    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, triggers) == []
    assert _query(db, starts) == upgraded


# ── 0029: access to the keyed data API ───────────────────────────────────────


def test_0029_seeds_the_two_tiers_create_all_seeds(tmp_path):
    """The revision and the models' listener each carry a copy of the defaults."""
    migrated = tmp_path / "migrated.db"
    direct = tmp_path / "direct.db"
    up = _alembic("upgrade", "head", db_path=migrated)
    assert up.returncode == 0, up.stdout + up.stderr
    built = _create_all(direct)
    assert built.returncode == 0, built.stderr

    tiers = "SELECT id, name, requests_per_minute, max_concurrent_streams, max_history_span_s FROM tiers ORDER BY id"
    expected = [(1, "contributor", 60, 2, 86400), (2, "customer", 600, 10, 604800)]
    assert _query(migrated, tiers) == expected
    assert _query(direct, tiers) == expected


# ── 0037: what Mender knows about each device, for the fleet pages ───────────


def test_0037_round_trips_the_fleet_mender_table_and_touches_nothing_else(tmp_path):
    db = tmp_path / "fleet-mender.db"
    before = _alembic("upgrade", "0036", db_path=db)
    assert before.returncode == 0, before.stdout + before.stderr
    others = "SELECT name FROM sqlite_master WHERE type IN ('table', 'index') AND name NOT LIKE '%fleet_mender%' ORDER BY name"
    held = _query(db, others)

    up = _alembic("upgrade", "0037", db_path=db)
    assert up.returncode == 0, up.stdout + up.stderr
    mine = "SELECT name FROM sqlite_master WHERE name LIKE '%fleet_mender%' AND sql IS NOT NULL ORDER BY name"
    assert _query(db, mine) == [("fleet_mender_devices",), ("ix_fleet_mender_devices_node_id",)]
    assert _query(db, others) == held
    con = sqlite3.connect(db)
    try:
        add = (
            "INSERT INTO fleet_mender_devices (mender_device_id, node_id, generated_at, reported_at, source) "
            "VALUES (?, ?, '2026-12-14 19:59:00', '2026-12-14 20:00:00', 'a-test-sender')"
        )
        # Two devices under one node_id, and one under none: the index is not unique.
        con.executemany(add, [("dev-a", "ret0123abcd"), ("dev-b", "ret0123abcd"), ("dev-c", None)])
        con.commit()
    finally:
        con.close()

    down = _alembic("downgrade", "0036", db_path=db)
    assert down.returncode == 0, down.stdout + down.stderr
    assert _query(db, "SELECT version_num FROM alembic_version") == [("0036",)]
    assert _query(db, mine) == []
    assert _query(db, others) == held

    again = _alembic("upgrade", "0037", db_path=db)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _query(db, "SELECT COUNT(*) FROM fleet_mender_devices") == [(0,)]


# ── 0039: computers linked to their owner ────────────────────────────────────


def test_0039_round_trips_and_keeps_the_nodes(tmp_path):
    db = tmp_path / "desktops.db"
    before = _alembic("upgrade", "0038", db_path=db)
    assert before.returncode == 0, before.stdout + before.stderr
    con = sqlite3.connect(db)
    try:
        con.execute("INSERT INTO nodes (node_id, node_ref) VALUES ('ret1a2b3c4d', 'nde1a2b3c4d00')")
        con.commit()
    finally:
        con.close()
    schema = "SELECT type, name FROM sqlite_master ORDER BY type, name"
    held, node = _query(db, schema), _query(db, "SELECT * FROM nodes")

    for _ in range(2):
        up = _alembic("upgrade", "0039", db_path=db)
        assert up.returncode == 0, up.stdout + up.stderr
        added = {name for kind, name in set(_query(db, schema)) - set(held) if kind == "table"}
        assert added == {"node_link_requests", "desktops", "probation_evidence"}
        assert _query(db, "SELECT * FROM nodes") == node
        con = sqlite3.connect(db)
        try:
            con.execute(
                "INSERT INTO desktops (node_id, device_type, linked_at) "
                "VALUES ('ret1a2b3c4d', 'desktop-linux-amd64', '2026-12-29 10:00:00')"
            )
            con.commit()
        finally:
            con.close()

        down = _alembic("downgrade", "0038", db_path=db)
        assert down.returncode == 0, down.stdout + down.stderr
        assert _query(db, schema) == held
        assert _query(db, "SELECT * FROM nodes") == node
