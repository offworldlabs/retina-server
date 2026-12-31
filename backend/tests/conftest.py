import asyncio
import atexit
import os
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import event

from tests.migration_helpers import _alembic

# Must be set before any backend module imports auth.py or routes/radar.py
os.environ.setdefault("RETINA_ENV", "test")
# No solver process pool under pytest: tests monkeypatch the compute functions,
# and an unpicklable closure cannot be shipped to a pool child.  See the
# _POOL_ENABLED comment in services/tasks/solver_pool.py.
os.environ.setdefault("SOLVER_POOL", "0")
# Keep background claiming off unless a test explicitly exercises it. Live
# TestClient workers otherwise compete with direct calls for dedup windows
# and counters. Tests opt in through core.state or a pass's mode argument.
os.environ.setdefault("KNOWN_LANE_MODE", "off")
# Both lanes must be off: lanes_armed() enables the worker hook when either
# lane is enabled. Dark-follow tests set their own mode.
os.environ.setdefault("DARK_FOLLOW_MODE", "off")
# Needed so the /api/radar/detections auth guard is active in tests.
os.environ.setdefault("RADAR_API_KEY", "test-key-abc123")
# A fixed node-fuzz salt, so every published coordinate the suite sees is the
# same on every machine and every CI run.  Without one, services/public_location
# falls back to a salt it generates and persists under backend/data/runtime/ —
# which a fresh CI checkout never has, so each run drew a new random offset for
# every node.  An offset that happens to point almost due east or west moves the
# latitude by less than the 4-decimal rounding of the published coordinate, and
# the receiver is then published at its true latitude (~0.5% of salts for a
# 0.5–1 km donut); the same holds for longitude and a near north/south offset.
# Any assertion that a published coordinate merely differs from the true one
# was therefore a lottery ticket.  Tests that need a specific salt still set
# their own (test_public_location.py); tests of the no-salt fallback delenv it.
os.environ.setdefault("NODE_FUZZ_SALT", "retina-test-suite-salt")
# services.node_retirement reads this per call, so an ambient value would reach
# the tests. Assigned rather than setdefault: a developer who has exported
# staging's own value (e2e-,synth-e2e-) would otherwise fail every test that
# force-retires the fixture's `live-node`, with nothing in the failure naming
# the variable as the cause.
os.environ["NODE_FORCE_RETIRE_PREFIXES"] = ""
# services.detection_mirror reads this once, in configure_from_env(), which the
# app lifespan calls and which every `with TestClient(app)` file therefore
# runs. Assigned rather than setdefault: a developer whose worktree carries
# production's backend/.env would otherwise arm the module for the rest of the
# session and have a stray background task post real frames to the real
# target with the real key.
os.environ["DETECTION_MIRROR_URL"] = ""
# services.tasks.tower_outcome_post starts from the app lifespan and posts the
# weekly tower-outcome summary whenever this token is set. Assigned rather than
# setdefault, so a token in a developer's exported env or backend/.env
# (load_dotenv never overrides) cannot make the suite post for real.
os.environ["TOWER_FINDER_FEEDBACK_TOKEN"] = ""
# The tower match task starts from the app lifespan and would ask TOWER_FINDER_URL
# for every active node's tower. Assigned rather than defaulted so a developer's
# environment can't turn it on in tests.
os.environ["TOWER_MATCH_ENABLED"] = "0"
# services.mender reads these per call (lookup_device, the mirror freshness gate),
# so a developer's exported or backend/.env value would reach the tests: with
# MENDER_SOURCE=mirror the fixture lookups go to an empty mirror instead of the
# stubbed API. Assigned blank so the defaults apply ("api", the stock max age).
os.environ["MENDER_SOURCE"] = ""
os.environ["MENDER_SYNC_TOKEN"] = ""
os.environ["MENDER_MIRROR_MAX_AGE_S"] = ""
# The public archive read limit (services/archive_rate_limit.py) is off for the
# suite. Every TestClient call comes from one source, "testclient", so a test
# reading the archive a few dozen times would be refused for a reason that has
# nothing to do with what it tests. Assigned rather than setdefault, so a value
# a developer exported or put in backend/.env (load_dotenv never overrides) does
# not reach the suite either. tests/test_archive_rate_limit.py turns it on.
os.environ["ARCHIVE_RATE_BURST"] = "0"
os.environ["ARCHIVE_RATE_PER_MINUTE"] = "0"
# The suite has no identity provider to authenticate against, so the route tests
# reach the admin endpoints through core.users' anonymous-admin bypass. That is an
# explicit opt-in and no longer follows from RETINA_ENV=test, so ask for it here.
# Set before core.users is imported: AUTH_BYPASS is derived once, at import.
os.environ.setdefault("AUTH_ALLOW_ANONYMOUS_ADMIN", "1")
# main.py binds RADAR_TCP_PORT in the app lifespan, and the fourteen test files
# using `with TestClient(app)` run that lifespan, so every process running the
# suite tries to bind the same port. Port 0 asks the kernel for a free one
# instead, which is safe because nothing reads the value back: RADAR_TCP_PORT is
# read once in main.py and used only to bind. This is what lets xdist workers
# run in parallel, and it retires the two-worktrees-at-once clash ONBOARDING
# describes under "Running tests" for the same underlying reason as the
# per-pid database path below.
os.environ["RADAR_TCP_PORT"] = "0"
# The arc-ux sim-ingest tests exercise routes main.py now mounts only behind
# this flag (the compose overlays all set it); the mount-gate test itself spawns
# child interpreters with an explicit env, so this parent-process default does
# not reach it.
os.environ.setdefault("SYNTHETIC_FLEET_ENABLED", "1")
# The suite truncates tables and creates schema, so it must never be pointed at
# a real database. A hard assignment, not setdefault: the README tells readers
# to export RETINA_DB_PATH to try a migration against a scratch file, and a
# setdefault would leave that value in place for a suite run in the same shell,
# which would then truncate whatever database the developer just pointed at.
# The pid makes the name unique per run: tempfile.gettempdir() resolves to the
# same per-user directory for every worktree of this repo on the machine, so a
# fixed filename is shared by concurrent suite runs. The autouse _clean_db
# fixture then DELETEs from another run's tables mid-test, and SQLite's WAL
# mode adds locking contention on top, producing nondeterministic failures.
_TEST_DB_PATH = Path(tempfile.gettempdir()) / f"retina-test-users-{os.getpid()}.db"
os.environ["RETINA_DB_PATH"] = str(_TEST_DB_PATH)


def _cleanup_test_db() -> None:
    # Safe to unlink unconditionally: the path is generated above from the
    # tempdir and this process's pid, so it can never alias a developer's real
    # database. WAL mode also leaves -wal/-shm siblings, and a crashed run can
    # leave a -journal; missing_ok covers a suite that never created the file.
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{_TEST_DB_PATH}{suffix}").unlink(missing_ok=True)


atexit.register(_cleanup_test_db)
# The suite builds its schema with create_all rather than a migration run per
# session. tests/test_migrations.py asserts the two agree.
os.environ.setdefault("RETINA_SCHEMA_SOURCE", "create_all")
# No object store, whatever the shell exports: a developer with a real bucket
# configured would otherwise have the suite write snapshots and backups into it.
# Empty rather than removed, which services.object_store reads as unset, so the
# load_dotenv() in main.py cannot fill them from a worktree's backend/.env either.
# Tests that want a store set one with tests.object_store_env.store_env. Imported
# last, after every default above: it imports services.object_store.
from tests.object_store_env import STORE_ENV_NAMES

for _name in STORE_ENV_NAMES:
    os.environ[_name] = ""


@pytest.fixture(autouse=True)
def _clean_db():
    """Truncate auth, push, alert, node and Mender mirror tables before each test.

    asyncio.run() leaves no current event loop behind, so a sync test cannot
    call asyncio.get_event_loop(). Async tests get theirs from pytest-asyncio.
    """
    from sqlalchemy import delete

    # Importing the mirror, push and alert models also registers their tables
    # for create_db_and_tables below.
    from core.anomaly_alerts import AnomalyAlert, AnomalyAlertLocation, AnomalyAlertObject, AnomalyAlertSetting
    from core.mender_mirror import MenderDevice, MenderSyncState
    from core.node_links import NodeLinkRequest
    from core.nodes import (
        Desktop,
        Node,
        NodeClaim,
        NodeClaimChallenge,
        NodeConfig,
        NodeEvent,
        NodeReport,
        NodeReregisterApproval,
        NodeReregisterHold,
        NodeToken,
        PolledRadar,
        PolledRadarEndpointHistory,
        ProbationEvidence,
    )
    from core.push import (
        NodePushEpisode,
        NodePushMute,
        NotificationPreference,
        PushLease,
        PushTicket,
        PushToken,
    )
    from core.users import (
        MagicLink,
        RetiredLegacyToken,
        SignInRequest,
        User,
        UserSession,
        async_session_maker,
        create_db_and_tables,
    )

    async def _setup():
        await create_db_and_tables()
        async with async_session_maker() as session:
            await session.execute(delete(MagicLink))
            await session.execute(delete(SignInRequest))
            await session.execute(delete(NodeLinkRequest))
            # Push rows before the sessions, accounts and nodes they hang off,
            # and tickets before the tokens they were sent to.
            await session.execute(delete(PushTicket))
            await session.execute(delete(PushToken))
            await session.execute(delete(NotificationPreference))
            await session.execute(delete(NodePushMute))
            await session.execute(delete(NodePushEpisode))
            # A lease left behind would keep the next test's watcher out until it expired.
            await session.execute(delete(PushLease))
            # Alert rows before the sessions and accounts they hang off. An
            # object's episode left behind would carry into the next test.
            await session.execute(delete(AnomalyAlert))
            await session.execute(delete(AnomalyAlertLocation))
            await session.execute(delete(AnomalyAlertSetting))
            await session.execute(delete(AnomalyAlertObject))
            # Sessions and retired cookies before the accounts they belong to,
            # as the node tables below go before nodes.
            await session.execute(delete(UserSession))
            await session.execute(delete(RetiredLegacyToken))
            # Accounts too. A row left behind outlives the test that made it:
            # a deactivated account refuses sign-in links, so one test
            # deactivating an account silently changes what every later test
            # in the session sees.
            await session.execute(delete(User))
            # Children before parent: node_events, polled_radars, node_configs,
            # node_tokens, node_claims, node_claim_challenges,
            # node_reregister_approvals, node_reregister_holds, node_reports,
            # desktops and probation_evidence all carry a foreign key to nodes (and
            # polled_radar_endpoint_history one to polled_radars), and PRAGMA
            # foreign_keys=ON (core/users.py) enforces it on every connection.
            await session.execute(delete(NodeEvent))
            await session.execute(delete(ProbationEvidence))
            await session.execute(delete(Desktop))
            await session.execute(delete(PolledRadarEndpointHistory))
            await session.execute(delete(PolledRadar))
            await session.execute(delete(NodeConfig))
            await session.execute(delete(NodeToken))
            await session.execute(delete(NodeClaimChallenge))
            await session.execute(delete(NodeClaim))
            await session.execute(delete(NodeReregisterApproval))
            await session.execute(delete(NodeReregisterHold))
            await session.execute(delete(NodeReport))
            await session.execute(delete(Node))
            # The Mender mirror: no keys to anything, but a snapshot left
            # behind would make the next test's mirror fresh.
            await session.execute(delete(MenderDevice))
            await session.execute(delete(MenderSyncState))
            await session.commit()

    asyncio.run(_setup())
    yield


@pytest.fixture(autouse=True)
def _isolate_state_snapshot(tmp_path):
    """Point the snapshot at a per-test path so runs cannot pollute each other.

    restore_snapshot() runs in the app lifespan and save_snapshot() on its way
    out, so any test that builds a TestClient was reading — and rewriting —
    the developer's real backend/data/state_snapshot.json.  That was invisible
    while the snapshot held only trust/reputation data, but simulation_config
    is now persisted too, so one run's PUTs came back as the next run's "fresh
    backend" and broke the only-if-set assertions in test_sim_ingest.
    Function-scoped rather than session-scoped: a shared path just relocates
    the leak from the repo into tmp.
    """
    from services import state_snapshot

    orig = state_snapshot._SNAPSHOT_PATH
    state_snapshot._SNAPSHOT_PATH = str(tmp_path / "state_snapshot.json")
    yield
    state_snapshot._SNAPSHOT_PATH = orig


@pytest.fixture(autouse=True)
def _isolate_node_sites(tmp_path):
    """Point the remembered placements at a per-test path, for the reasons above."""
    from services import node_sites

    orig = node_sites._PLACEMENTS_FILE
    node_sites._PLACEMENTS_FILE = tmp_path / "node_sites.json"
    yield
    node_sites._PLACEMENTS_FILE = orig


@pytest.fixture(autouse=True)
def _reset_module_state():
    """Reset every module-level mutable store before each test.

    Each module owns a `_reset_for_tests()` beside the stores it declares, so
    the authoritative list lives with the code, not here.  The predecessor of
    this fixture reset 3 of ~50 stores; everything else leaked across tests —
    most dangerously frame_processor's wall-clock feed caches, which handed
    one test's detection_arcs/ground_truth to the next test verbatim.
    """
    from core import state
    from routes import admin
    from services import (
        aircraft_feed,
        alerting,
        anomaly_events,
        archive_rate_limit,
        dark_follow,
        feed_helpers,
        frame_processor,
        infrastructure,
        known_claiming,
        node_bias,
        node_linking,
        node_refs,
        node_sites,
        probation,
        probation_evidence,
        publication,
        registry_mirror,
        tcp_handler,
        track_gates,
    )
    from services.tasks import adsb_snapshot, analytics_refresh, known_lane, periodic, solver

    for mod in (
        state,
        frame_processor,
        aircraft_feed,
        anomaly_events,
        track_gates,
        feed_helpers,
        solver,
        known_lane,
        analytics_refresh,
        alerting,
        tcp_handler,
        known_claiming,
        dark_follow,
        node_bias,
        node_linking,
        node_refs,
        node_sites,
        probation,
        probation_evidence,
        publication,
        registry_mirror,
        infrastructure,
        periodic,
        admin,
        archive_rate_limit,
        adsb_snapshot,
    ):
        mod._reset_for_tests()
    yield


@pytest.fixture(scope="session")
def _node_schema_template(tmp_path_factory):
    """Migrate once into a template database that node_session copies per test.

    A full `alembic upgrade head` subprocess per test made suite time grow
    linearly as node-model tests were added. Session scope makes pytest build
    this exactly once regardless of test order or which test asks for it
    first, and a failure here surfaces as this fixture's own error rather than
    a confusing per-test one.
    """
    db_path = tmp_path_factory.mktemp("node_schema_template") / "nodes.db"
    result = _alembic("upgrade", "head", db_path=db_path)
    assert result.returncode == 0, result.stderr
    return db_path


@pytest.fixture
async def node_session(tmp_path, _node_schema_template):
    """An AsyncSession against a per-test database with migrations applied.

    Copied (shutil.copyfile) from the session-scoped template built by
    _node_schema_template rather than migrated fresh, so each test still gets
    its own file and the node tests still exercise the migrated schema rather
    than the one create_all builds, without paying for a fresh subprocess per
    test. Nothing is shared between tests, so ordering cannot matter.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from core.users import _set_sqlite_pragmas

    db_path = tmp_path / "nodes.db"
    shutil.copyfile(_node_schema_template, db_path)

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    # Production's pragmas in full. Tests that run the poller open more
    # connections through this engine, and only WAL lets their reads overlap the
    # test's commits as they do on the droplets. The foreign keys among them are
    # what test_a_config_for_an_unknown_node_is_rejected depends on.
    event.listen(engine.sync_engine, "connect", _set_sqlite_pragmas)

    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def seeded_node(node_session):
    """One active node, flushed but not committed, for tests that need a token's
    foreign key to hold.

    Flushed rather than committed so a test can still exercise the rollback path
    the flush-not-commit contract in services/node_auth.py rests on.
    """
    from core.nodes import Node

    node = Node(node_id="ret1a2b3c4d", node_ref="nde1a2b3c4d00", board_model="raspberrypi5-4gb")
    node_session.add(node)
    await node_session.flush()
    return node


# ── v1 node API fixtures ─────────────────────────────────────────────────────
#
# Shared by the registration, config, detection and heartbeat suites, which are
# written against these signatures in parallel, so a name or an arity here is a
# contract rather than a local choice. tests/test_node_fixtures.py exercises
# each one, so a drift fails there rather than across four suites at once.
#
# Everything below imports backend modules inside the function body, per the
# module preamble: those environment variables have to be in place before the
# first backend import happens.

_NODE_ID = "ret1a2b3c4d"

# The column values a seeded configuration carries, transcribed from
# tests/test_node_pipeline.py so both agree on the geometry the pipeline
# assertions read. beam_azimuth_deg is present and null: null is broadside,
# and validate_config requires the key rather than defaulting it.
_NODE_CONFIG_VALUES = {
    "rx_lat": 51.42,
    "rx_lon": -0.91,
    "rx_alt_ft": 120.0,
    "tx_lat": 51.37,
    "tx_lon": -0.88,
    "tx_alt_ft": 900.0,
    "tx_callsign": "Crystal Palace",
    "fc_hz": 570_000_000.0,
    "fs_hz": 2_000_000.0,
    "beam_width_deg": 41.0,
    "beam_azimuth_deg": None,
    "max_range_km": 50.0,
    "cpi_s": 0.5,
    "delay_tolerance_us": 6.67,
    "doppler_tolerance_hz": 5.0,
}

# Enough of a PEM for lookup_device to carry through to auth_set_pubkey. The
# fingerprint it derives is incidental here; tests/test_mender_lookup.py owns
# pinning that against a real key.
_MENDER_PUBKEY = "-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n"


def _mender_device(node_id: str, status: str, auth_sets: list) -> dict:
    """One entry of the management API's device list.

    Same shape as tests/test_mender_lookup.py's `_device`, which is where the
    wire format is pinned.
    """
    return {"id": "b7e2", "identity_data": {"node_id": node_id}, "status": status, "auth_sets": auth_sets}


def _serve_mender_devices(monkeypatch, devices: list) -> None:
    """Answer every Mender request with `devices`.

    A list rather than a single device because lookup_device fetches the whole
    device list and filters client side on identity_data.node_id, which is also
    why the fixtures below need the node_id they are meant to describe.
    """
    import httpx

    from services import mender

    async def _handler(_request: "httpx.Request") -> "httpx.Response":
        return httpx.Response(200, json=devices)

    monkeypatch.setattr(mender, "_transport", httpx.MockTransport(_handler))


@pytest.fixture()
def client():
    """A TestClient against the main app, with the lifespan run, less the mail outbox's worker.

    The context-manager form starts the background tasks, so a test asserting on
    what a handler left in state.frame_queue wants `node_client` below instead.

    The outbox worker is the one task left out. It sends whatever is due at its
    next poll or wake, and with mail configured (tests/claim_mail_helpers.py) the
    send succeeds, so a test asserting that a mail it queued is still queued, or
    was cancelled, would pass or fail by where that poll fell. Mail queued under
    this client stays as the test left it until the test drains it by hand with
    mail_outbox.run_once. A test that wants the app's own worker sending runs the
    lifespan itself, as tests/test_magic_link_routes.py does.
    """
    from fastapi.testclient import TestClient

    from main import app
    from services import mail_outbox

    async def _no_mail_worker() -> None:
        """Returns at once, as an unarmed background task does."""

    with ExitStack() as stack:
        # Swapped only while the lifespan starts, which is when it looks the
        # worker up, so a test that starts a worker of its own gets the real one.
        with patch.object(mail_outbox, "outbox_worker_task", _no_mail_worker):
            c = stack.enter_context(TestClient(app, raise_server_exceptions=False))
        yield c


@pytest.fixture
def node_client(node_session):
    """A TestClient whose requests read and write the per-test node database.

    Constructed bare rather than as `with TestClient(...)`. The context-manager
    form runs the app lifespan, which starts the frame processor workers that
    drain state.frame_queue; those would race any detection test asserting on
    what a handler queued.

    The get_async_session override is the point of the fixture: without it a
    request would reach core.users' own session maker and the main database,
    while the test seeds and asserts against node_session's migrated one.

    One constraint that constrains the handlers too: a bare TestClient runs each
    request on its own portal, thread and event loop, so node_session is driven
    from a different loop than the test body. That holds on the pinned aiosqlite
    and SQLAlchemy, and a test that awaits the same session from both sides is
    resting on it rather than on anything guaranteed. Assert through a fresh
    query after the request rather than on objects the handler left attached.
    """
    from fastapi.testclient import TestClient

    import main
    from core.users import get_async_session

    async def _override_session():
        yield node_session

    saved = dict(main.app.dependency_overrides)
    main.app.dependency_overrides[get_async_session] = _override_session
    client = TestClient(main.app, raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()
        # Mutated in place rather than rebound: the app is a module-level
        # singleton shared with every other suite, so what matters is that the
        # dict it holds ends the test as it started.
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(saved)


@pytest.fixture
def accepted_in_mender(monkeypatch):
    """accepted_in_mender(node_id): Mender knows the node and has accepted it,
    with the public key given as a PEM where the test signs with its other half."""

    def _accept(node_id: str, pubkey: str = _MENDER_PUBKEY) -> None:
        auth_set = {"id": "as-1", "status": "accepted", "pubkey": pubkey}
        _serve_mender_devices(monkeypatch, [_mender_device(node_id, "accepted", [auth_set])])

    return _accept


@pytest.fixture
def pending_in_mender(monkeypatch):
    """pending_in_mender(node_id): the node has enrolled but nothing has accepted it.

    Distinct from unknown_in_mender by design: the two are the same 403 on the
    wire but different operator actions, and during bring-up most of the fleet
    sits here.
    """

    def _pend(node_id: str) -> None:
        _serve_mender_devices(monkeypatch, [_mender_device(node_id, "pending", [])])

    return _pend


@pytest.fixture
def unknown_in_mender(monkeypatch):
    """unknown_in_mender(node_id): Mender answers, and has never heard of the node.

    A device with another identity rather than an empty list, so the fixture
    also stands on the client-side identity filter rather than on there being
    nothing to filter. The decoy identity is derived from the requested one so
    that no caller can collide with it by choosing a particular node_id.
    """

    def _unknown(node_id: str) -> None:
        decoy = "retffffffff" if node_id != "retffffffff" else "ret00000000"
        _serve_mender_devices(monkeypatch, [_mender_device(decoy, "accepted", [])])

    return _unknown


@pytest.fixture
def mender_down(monkeypatch):
    """mender_down(): Mender cannot be asked at all, so lookup_device raises.

    No node_id argument, unlike the three above: nothing gets as far as the
    identity filter.
    """

    def _down() -> None:
        import httpx

        from services import mender

        async def _handler(_request: "httpx.Request") -> "httpx.Response":
            raise httpx.ConnectTimeout("no route")

        monkeypatch.setattr(mender, "_transport", httpx.MockTransport(_handler))

    return _down


@pytest.fixture
def alerts(monkeypatch):
    """Every send_alert call, as (alert_type, message, meta) tuples in order.

    Only a handler that resolves send_alert at call time is captured, which
    means a function-local `from services.alerting import send_alert` the way
    services/node_pipeline.py does it. A module-level import in a handler binds
    the real function before this patch lands, so the call would fire for real
    and the list would stay silently empty.
    """
    from services import alerting

    captured: list[tuple[str, str, dict | None]] = []

    def _capture(alert_type: str, message: str, meta: dict | None = None) -> None:
        captured.append((alert_type, message, meta))

    monkeypatch.setattr(alerting, "send_alert", _capture)
    return captured


@pytest.fixture
async def registered_node(node_session):
    """(token, node_id) for one active node at config version 1, seeded directly.

    Deliberately does not go through POST /v1/nodes/register. The config,
    detection and heartbeat suites are written before the registration handler
    exists, and a bug in registration should fail the registration tests rather
    than all four suites at once.

    The configuration is passed through services.node_config.validate_config so
    the fixture cannot drift into a config the real validator would reject.
    register_with_pipeline puts the node into state.connected_nodes, without
    which the heartbeat handler raises KeyError; see prime_pipeline's docstring
    for why nothing else would put it back.

    Committed rather than flushed, unlike seeded_node above: a handler that
    rolls back its own transaction would otherwise take the seed with it.
    """
    from datetime import UTC, datetime

    from core.nodes import Node, NodeConfig
    from services import node_auth, node_config, node_pipeline

    config = node_config.validate_config(dict(_NODE_CONFIG_VALUES))
    node = Node(
        node_id=_NODE_ID,
        node_ref=node_auth.mint_node_ref(),
        board_model="raspberrypi5-4gb",
        status="active",
        active_config_version=1,
        # Stamped as registration stamps it, so the node is primed online.
        last_seen_at=datetime.now(UTC),
    )
    node_session.add(node)
    node_session.add(NodeConfig(node_id=_NODE_ID, version=1, **config))
    await node_session.flush()
    token = await node_auth.mint_token(node_session, _NODE_ID)
    await node_pipeline.register_with_pipeline(node_session, node)
    await node_session.commit()
    return token, _NODE_ID


@pytest.fixture
def penalties_on():
    """Turn reputation penalties on for one test (or class), then restore.

    The deployed default is REPUTATION_PENALTY_SCALE=0 — core/state.py sets it
    process-wide at import, so under the suite no penalty lands and no node
    blocks.  That is the behaviour worth having as the ambient one: a test
    that never asks for penalties is then running against what production
    runs.  Every test that asserts a penalty *does* land asks for this fixture
    explicitly, which also keeps the gate tests honest — a gate test asserting
    "no penalty was recorded" proves nothing if penalties could not be
    recorded at all.

    Deliberately not autouse: an autouse version would make the whole suite
    exercise a configuration no deployment runs.
    """
    from retina_analytics.reputation import NodeReputation, set_penalty_scale

    previous = NodeReputation.penalty_scale
    set_penalty_scale(1.0)
    try:
        yield 1.0
    finally:
        set_penalty_scale(previous)
