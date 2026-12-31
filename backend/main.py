"""retina-server API — slim app factory.

All business logic lives in dedicated packages:
  core/       – shared mutable state
  services/   – TCP handler, frame processor, background tasks, storage
  clients/    – external API clients (adsb.lol, adsb-service, DigitalOcean)
  pipeline/   – passive radar signal processing
  routes/     – FastAPI APIRouter modules

Node trust, reputation, coverage and cross-node analysis come from the
retina-analytics library in libs/.
"""

import logging
import os
import sys

# Force the image-fresh constants.py to win over any stale copy that may live
# in the /app/backend/config named volume on existing servers. start.sh sets
# PYTHONPATH=/app/deploy/config-image, but uvicorn injects the working dir
# (/app/backend) at sys.path[0] AFTER PYTHONPATH is read, so the volume copy
# was being resolved first. Inserting from inside the running process is the
# only place we can guarantee priority — and the deploy keeps booting even
# when the cp-refresh in start.sh fails on a root-owned volume. Safe no-op
# outside the container, since the override directory only exists in the
# Docker image. See commit 19a305b for the original (insufficient) attempt.
_image_config_root = "/app/deploy/config-image"
if os.path.isdir(_image_config_root) and _image_config_root not in sys.path:
    sys.path.insert(0, _image_config_root)

# Logging is configured here, ahead of the app imports, because the first call
# to reach the root logger decides its handler and level, and the imports make
# one: a module that logs through the root logger while it is imported
# (routes/radar.py and services/tcp_handler.py do, when the keys they check are
# unset) runs basicConfig() at WARNING. Configured after them, as it used to be,
# the call here did nothing, so no INFO line was written, mail logged by
# MAIL_TRANSPORT=log among them, and LOG_LEVEL was ignored. The level is set
# again once backend/.env is loaded, below. A host that configured the root
# logger before importing this module, pytest's log capture or a uvicorn
# --log-config that names a root, keeps its own configuration.


def _log_level(*, warn: bool = False) -> int:
    """LOG_LEVEL, a level name in any case; INFO when it is unset or names none."""
    raw = os.getenv("LOG_LEVEL", "").strip()
    level = logging.getLevelNamesMapping().get(raw.upper() or "INFO")
    if level is None and warn:
        logging.getLogger(__name__).warning("LOG_LEVEL=%s names no logging level; logging at INFO.", raw)
    return logging.INFO if level is None else level


# Libraries that log their own traffic are held at WARNING, whatever LOG_LEVEL
# says. httpx writes an INFO line with the full URL for every request it makes:
# each once-a-second poll of a registered radar names its owner's address and
# port, and each alert names the webhook's workspace and channel ids, which
# services/alerting.py keeps out of its own lines. At DEBUG, httpcore traces
# every connection, urllib3 and botocore write out each object store request
# (botocore with its signed headers and the response body), and aiosqlite every
# statement it runs with its arguments, the addresses mail goes to among them.
# DEBUG is for the backend's own detail; a run that needs one of these libraries
# can name it in a uvicorn --log-config, which this module leaves alone. A level
# above WARNING applies to them too, so none is louder than the rest of the log.
_QUIET_LIBRARIES = ("httpx", "httpcore", "urllib3", "botocore", "boto3", "s3transfer", "aiosqlite", "websockets")


def _apply_log_level(level: int) -> None:
    logging.getLogger().setLevel(level)
    for name in _QUIET_LIBRARIES:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


_owns_logging = not logging.getLogger().handlers
if _owns_logging:
    logging.basicConfig()
    _apply_log_level(_log_level())

import asyncio
import json
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from config.constants import CUSTODY_CHAIN_ENTRY_MAX_BODY_BYTES, REPUTATION_PENALTY_SCALE
from core import state
from core.data_access import RefusedUpgradeLogFilter
from core.env_parsing import parse_comma_list
from pipeline.passive_radar import DEFAULT_NODE_CONFIG, PassiveRadarPipeline
from routes.account import router as account_router
from routes.admin import router as admin_router
from routes.admin_access import router as admin_access_router
from routes.admin_desktops import router as admin_desktops_router
from routes.admin_infrastructure import router as admin_infrastructure_router
from routes.admin_polled_radars import router as admin_polled_radars_router
from routes.adsb_archive import router as adsb_archive_router
from routes.analytics import router as analytics_router
from routes.anomaly_alerts import router as anomaly_alerts_router
from routes.api_keys import router as api_keys_router
from routes.archive import router as archive_router
from routes.auth import router as auth_router
from routes.custody import router as custody_router
from routes.data_stream import router as data_stream_router
from routes.data_v1 import router as data_v1_router
from routes.detections_archive import router as detections_archive_router
from routes.fleet_mender_sync import router as fleet_mender_sync_router
from routes.health import router as health_router
from routes.link import LinkCodeLogFilter
from routes.link import router as link_router
from routes.map_nodes import router as map_nodes_router
from routes.mender_sync import router as mender_sync_router
from routes.node_responses import API_DESCRIPTION
from routes.nodes import NODE_API_TAGS, NODE_BODY_LIMITS, install_error_handlers
from routes.nodes import router as nodes_router
from routes.output import router as output_router
from routes.owner import router as owner_router
from routes.polled_radar_registration import router as polled_radar_registration_router
from routes.radar import router as radar_router
from routes.reference import router as reference_router
from routes.registry_sync import receiving_enabled as registry_receiving_enabled
from routes.registry_sync import router as registry_sync_router
from routes.sim_ingest import router as sim_ingest_router
from routes.sim_ingest import synthetic_fleet_enabled
from routes.sky_aircraft import router as sky_aircraft_router
from routes.sky_objects import router as sky_objects_router
from routes.stats import router as stats_router
from routes.streaming import router as streaming_router
from routes.test import router as test_router
from routes.tracks_archive import router as tracks_archive_router
from routes.well_known import router as well_known_router
from services import (
    anomaly_alert_config,
    anomaly_alert_watcher,
    blah2_poller,
    detection_mirror,
    mail_events,
    mail_outbox,
    node_activity,
    performance_store,
    probation_evidence,
    publication,
    push_config,
    push_watcher,
    registry_mirror,
    sky_aircraft,
    sky_satellites,
)
from services.alerting import log_destination
from services.archive_rate_limit import RATE_LIMITED_RESPONSES, limit_archive_read
from services.runtime_coverage import start as _start_coverage
from services.runtime_coverage import stop as _stop_coverage
from services.state_snapshot import SAVE_INTERVAL_S, restore_snapshot, save_snapshot
from services.tasks import (
    adsb_fallback_task,
    adsb_snapshot_task,
    adsb_truth_fetcher,
    aircraft_flush_task,
    analytics_refresh_task,
    archive_flush_task,
    archive_lifecycle_task,
    coverage_constraints_task,
    feed_gc_task,
    frame_processor_loop,
    health_monitor_task,
    heartbeat_task,
    prune_synthetic_nodes,
    reputation_evaluator,
    retire_disposable_nodes_task,
    server_clock_task,
    start_solver_workers,
    stop_solver_workers,
    storage_refresh_task,
    track_flush_task,
    users_backup_task,
)
from services.tasks.aircraft_db_refresh import aircraft_db_refresh_task
from services.tasks.entitlement_refresh import entitlement_refresh_task
from services.tasks.executor import task_executor, unfinished_task_executors
from services.tasks.fleet_history import fleet_history_task
from services.tasks.link_sweep import link_sweep_task
from services.tasks.mender_token_check import mender_token_check_task
from services.tasks.performance_refresh import performance_refresh_task
from services.tasks.solver import solver_workers_stopping
from services.tasks.tower_match_refresh import tower_match_refresh_task
from services.tasks.tower_outcome_post import tower_outcome_post_task
from services.tcp_handler import handle_tcp_client

load_dotenv()
# backend/.env may name a LOG_LEVEL the environment did not.
if _owns_logging:
    _apply_log_level(_log_level(warn=True))
# uvicorn logs an ERROR for each websocket the data API refuses before its
# handshake, a denial response it sent whole; see RefusedUpgradeLogFilter. On
# its logger, whoever configured logging, since that error is uvicorn's own.
logging.getLogger("uvicorn.error").addFilter(RefusedUpgradeLogFilter())
# And its access log prints each request's path, which on the link page's routes
# holds the code that links a computer.
logging.getLogger("uvicorn.access").addFilter(LinkCodeLogFilter())

log_destination()

TCP_PORT = int(os.getenv("RADAR_TCP_PORT", "3012"))

# ── Global pipeline (default geometry for file-loaded data) ───────────────────
_TAR1090_DATA_DIR = os.path.join(os.path.dirname(__file__), "tar1090_data")
os.makedirs(_TAR1090_DATA_DIR, exist_ok=True)

radar_pipeline = PassiveRadarPipeline(DEFAULT_NODE_CONFIG)

# Write initial receiver.json
with open(os.path.join(_TAR1090_DATA_DIR, "receiver.json"), "w") as _f:
    json.dump(radar_pipeline.generate_receiver_json(), _f)

# Inject pipeline reference into route modules that need it
from routes import radar as _radar_mod  # noqa: E402
from routes import test as _test_mod

_radar_mod.init(radar_pipeline)
_test_mod.init(radar_pipeline)


# ── Lifespan: TCP server + background tasks ───────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    if solver_workers_stopping():
        raise RuntimeError("Previous solver workers are still stopping")
    if unfinished := unfinished_task_executors():
        raise RuntimeError(f"Previous background work is still running: {unfinished}")
    # The anonymous-admin bypass, said out loud once per boot.
    #
    # AUTH_ALLOW_ANONYMOUS_ADMIN=1 is a local-development convenience that no
    # deployed environment sets, so this line on a droplet means the bypass has
    # been restored to one — and it is not one guard among several, it is the
    # whole of the admin boundary
    # (core.users._derive_auth_flags, tests/test_auth.py).  The public surfaces
    # go to some length to publish displaced receiver positions and to withhold
    # private nodes entirely; the admin surfaces behind that boundary serve the
    # true ones, and while this is set they serve them to anyone who asks.
    #
    # A log line, not a refusal: local development has no Access assertion, so
    # refusing here would leave a laptop with no way into the console, and the
    # default is deliberately not this module's to change.
    # WARNING level so it survives the default
    # LOG_LEVEL and lands in the deploy's own logs rather than only in a
    # developer's terminal.
    from core.users import AUTH_BYPASS

    if AUTH_BYPASS:
        logging.warning(
            "AUTH_ALLOW_ANONYMOUS_ADMIN=1: every caller is an anonymous admin. The admin API "
            "serves TRUE node locations, which the public map is built to withhold — treat this "
            "deployment as publishing operator addresses to anyone who finds an admin route."
        )

    # Where sign-in mail is going, said out loud once per boot. Loud when it is
    # going to this log rather than to a mailbox.
    from services import mail, review_sign_in

    mail.log_destination()

    # And whether one account also signs in with a fixed code.
    review_sign_in.log_state()

    # Start runtime coverage if COVERAGE_ENABLED=1
    _start_coverage()

    # Seed runtime-config overlay from source defaults / legacy volume copy.
    # Idempotent: only fills in files that don't already exist in data/runtime/.
    from core.runtime_config import migrate_defaults_into_runtime

    migrate_defaults_into_runtime()

    # No-op everywhere except tests (RETINA_SCHEMA_SOURCE guards create_all off
    # otherwise). The schema comes from Alembic migrations instead: deploy/start.sh
    # runs them before uvicorn starts, and `just setup` runs them for local dev.
    from core.users import create_db_and_tables

    await create_db_and_tables()

    # Prime visibility after the schema is ready. A cold failure withholds public
    # data while leaving the owner aircraft feed available.
    publication.invalidate()
    try:
        publication.private_node_ids()
    except publication.PublicationUnavailable:
        logging.exception("Publication policy unavailable at startup; public data withheld")

    # Load the v1 fleet into the in-process registries. All three start empty in
    # a fresh process and only registration writes to them, so without this a
    # deploy drops every node out of the pipeline and nothing puts it back: the
    # node client follows the spec and does not re-register unprompted. Must
    # precede the frame workers below, or the first frames after a restart
    # arrive for a node the associator has never seen.
    from services.node_pipeline import prime_pipeline_at_startup

    await prime_pipeline_at_startup()

    # Set at import in core/state.py (it must precede the restore below); said
    # here, after logging is configured, so a deploy log says plainly whether
    # node reputation penalties are on.
    logging.info(
        "Node reputation penalty scale: %.3g (%s)",
        REPUTATION_PENALTY_SCALE,
        "penalties DISABLED — no node can be blocked" if REPUTATION_PENALTY_SCALE == 0 else "penalties active",
    )

    # The routes read node performance from memory, so it loads before they answer,
    # with the job switched off too.
    await asyncio.to_thread(performance_store.reload)

    # Restore persisted state before accepting connections
    restored = restore_snapshot()

    from services.alerting import send_alert

    send_alert("server_start", "RETINA server started", {"restored": restored})

    connections: dict[asyncio.Task, asyncio.StreamWriter] = {}
    accepting = True

    def accept_client(reader, writer):
        if not accepting:
            writer.close()
            return
        task = asyncio.create_task(handle_tcp_client(reader, writer))
        connections[task] = writer

        def finished(completed):
            connections.pop(completed, None)
            writer.close()
            if not completed.cancelled() and (error := completed.exception()) is not None:
                logging.error("Radar TCP handler failed", exc_info=(type(error), error, error.__traceback__))

        task.add_done_callback(finished)

    server = await asyncio.start_server(accept_client, "0.0.0.0", TCP_PORT)
    addrs = ", ".join(str(s.getsockname()) for s in server.sockets)
    logging.info("Radar TCP server listening on %s", addrs)
    async with server:
        tasks: list[asyncio.Task] = []
        try:
            # Start background daemon threads for multinode LM solving.
            # These drain solver_queue independently of frame workers.
            start_solver_workers()

            async def _snapshot_loop():
                """Save state snapshot periodically."""
                async with task_executor("state-snapshot") as run:
                    while True:
                        await asyncio.sleep(SAVE_INTERVAL_S)
                        try:
                            await run(save_snapshot)
                        except Exception:
                            logging.exception("State snapshot save failed")

            # Unset DETECTION_MIRROR_URL leaves this unarmed, and mirror_task then
            # returns at once, so the task list is the same shape in every
            # environment.
            detection_mirror.configure_from_env()
            # On the same targets; unarmed wherever the detection mirror is.
            registry_mirror.configure_from_env()

            for task_fn in (
                server.serve_forever,
                reputation_evaluator,
                server_clock_task,
                prune_synthetic_nodes,
                retire_disposable_nodes_task,
                adsb_truth_fetcher,
                # Returns at once unless ADSB_FALLBACK_ENABLED=1.
                adsb_fallback_task,
                feed_gc_task,
                archive_flush_task,
                track_flush_task,
                adsb_snapshot_task,
                archive_lifecycle_task,
                users_backup_task,
                link_sweep_task,
                node_activity.activity_flush_task,
                probation_evidence.evidence_flush_task,
                entitlement_refresh_task,
                # Returns at once when AIRCRAFT_DB_ENABLED=0.
                aircraft_db_refresh_task,
                # Returns at once when PERFORMANCE_JOB_ENABLED=0.
                performance_refresh_task,
                # Returns at once when TOWER_FINDER_FEEDBACK_TOKEN is unset.
                tower_outcome_post_task,
                # Returns at once when TOWER_MATCH_ENABLED=0.
                tower_match_refresh_task,
                analytics_refresh_task,
                coverage_constraints_task,
                storage_refresh_task,
                # The fleet's day, once a day. Returns at once when FLEET_HISTORY_ENABLED=0.
                fleet_history_task,
                detection_mirror.mirror_task,
                registry_mirror.mirror_task,
                # Returns at once unless POLLED_RADAR_POLLING_ENABLED=1.
                blah2_poller.poller_task,
                # Sends what the mail outbox holds; safe in every process at once.
                mail_outbox.outbox_worker_task,
                # Returns at once unless the Cloudflare mail events queue is configured.
                mail_events.events_task,
                health_monitor_task,
                # Returns at once unless registration reads Mender's API with a MENDER_PAT.
                mender_token_check_task,
                heartbeat_task,
                _snapshot_loop,
            ):
                tasks.append(asyncio.create_task(task_fn()))
            # Not started at all with PUSH_NOTIFICATIONS_ENABLED off, so nothing is read, written or sent.
            if push_config.enabled():
                tasks.append(asyncio.create_task(push_watcher.watch_task()))
            # Not started unless alerts are active; otherwise no account's live location or alert is kept.
            if anomaly_alert_config.active():
                tasks.append(asyncio.create_task(anomaly_alert_watcher.watch_task()))
            else:
                await anomaly_alert_watcher.purge_inactive()
            tasks.append(asyncio.create_task(aircraft_flush_task(radar_pipeline)))
            # One owned executor per shard preserves each node's frame ordering
            # while letting different shards process concurrently.
            for shard in range(state.frame_queue.shard_count):
                tasks.append(asyncio.create_task(frame_processor_loop(radar_pipeline, shard)))
            yield
        finally:
            # Stop ingress before cancelling consumers. Awaiting cancellation
            # also lets task-owned executors finish their in-flight work.
            accepting = False
            server.close()
            clients = list(connections.items())
            for task, writer in clients:
                writer.close()
                task.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, *(task for task, _ in clients), return_exceptions=True)
            # After the cancelled flush task has finished, so a write it was
            # cancelled in cannot return its batch to the buffer behind this one.
            try:
                await node_activity.flush_activity()
            except Exception:
                logging.exception("Final activity flush failed")
            try:
                await probation_evidence.flush_evidence()
            except Exception:
                logging.exception("Final probation evidence flush failed")
            await server.wait_closed()
            workers_stopped = await asyncio.to_thread(stop_solver_workers)
            unfinished = unfinished_task_executors()
            quiescent = workers_stopped and not unfinished
            if not quiescent:
                logging.error(
                    "Skipping final state, detection and track archive writes: "
                    "solver stopped=%s, unfinished executors=%s",
                    workers_stopped,
                    unfinished,
                )

            if quiescent:
                # Persistence follows worker shutdown, including both a pending
                # failed track batch and records accumulated since that failure.
                try:
                    save_snapshot()
                except Exception:
                    logging.exception("Final state snapshot failed")
                from services.frame_processor import flush_all_archive_buffers
                from services.tasks.track_archive import flush_track_archive_buffer

                try:
                    flush_all_archive_buffers()
                except Exception:
                    logging.exception("Final detection archive flush failed")
                try:
                    while flush_track_archive_buffer() is not None:
                        pass
                except Exception:
                    logging.exception("Final track archive flush failed; batch remains pending")

            # Not gated on quiescence: the ADS-B batches have one writer, their
            # own flush, which holds the flush lock for its whole run, so a free
            # lock is the whole condition, whatever else is still busy.
            from services.tasks.adsb_snapshot import final_flush_adsb_snapshots

            try:
                final_flush_adsb_snapshots()
            except Exception:
                logging.exception("Final ADS-B snapshot flush failed")

            from clients import digitalocean
            from services.tasks.periodic import close_http_clients

            try:
                if "adsb-lol" not in unfinished:
                    await close_http_clients()
            except Exception:
                logging.exception("HTTP client shutdown failed")
            try:
                await digitalocean.aclose()
            except Exception:
                logging.exception("DigitalOcean client shutdown failed")
            try:
                await sky_aircraft.aclose()
            except Exception as exc:
                # The class alone: an engine error can carry a position it was asked about.
                logging.error("Sky aircraft client shutdown failed: %s", type(exc).__name__)
            try:
                await sky_satellites.aclose()
            except Exception as exc:
                # The class alone: an httpx error's text carries the URL.
                logging.error("Sky satellites client shutdown failed: %s", type(exc).__name__)
            try:
                from services import sky_balloons

                await sky_balloons.aclose()
            except Exception as exc:
                # The class alone: an httpx or websockets error's text carries the URL.
                logging.error("Sky balloons feed shutdown failed: %s", type(exc).__name__)
            try:
                from services import sky_launches

                await sky_launches.aclose()
            except Exception as exc:
                # The class alone: an httpx error's text carries the URL.
                logging.error("Sky launches client shutdown failed: %s", type(exc).__name__)
            try:
                if quiescent:
                    state.node_analytics.save_coverage_maps()
                    logging.info("Coverage maps saved to %s", state.COVERAGE_STORAGE_DIR)
            except Exception:
                logging.exception("Final coverage map save failed")
            finally:
                _stop_coverage()


# ── App factory ───────────────────────────────────────────────────────────────

_MAX_BODY_BYTES = int(os.getenv("MAX_REQUEST_BODY_BYTES", str(5 * 1024 * 1024)))  # 5 MB


class LimitUploadSize(BaseHTTPMiddleware):
    """Reject requests with Content-Length exceeding the limit for their path.

    `limits` and `detail_limits` map a full request path to its own cap; any path
    in neither falls back to the global `_MAX_BODY_BYTES`. The node caps are far tighter than that
    default because registration is unauthenticated, so its cap is the only thing
    between an anonymous caller and the JSON parser.

    A path in `limits` is also refused in the node API's error taxonomy,
    `{"error": "too_large"}`, which is what the node client parses. Everything
    else, a path in `detail_limits` included, keeps the `{"detail": ...}` shape
    its callers already expect; `detail_limits` is for a path that needs a cap
    above the global one, such as the custody batch upload. The wire
    contract declares no 413 for any endpoint, so the code is chosen to match the
    taxonomy rather than transcribed from the spec.

    Only `Content-Length` is checked, so a chunked request carries no cap here.
    Cloudflare fronts every deployed environment and caps there too; this is the
    origin's own copy of that bound rather than the whole of it.
    """

    def __init__(
        self,
        app,
        limits: dict[str, int] | None = None,
        detail_limits: dict[str, int] | None = None,
    ):
        super().__init__(app)
        self._limits = limits or {}
        self._detail_limits = detail_limits or {}

    async def dispatch(self, request: Request, call_next):
        # scope["path"] rather than request.url.path, which rebuilds and reparses
        # a whole URL object on every request through the app. The trailing slash
        # is stripped because this runs ahead of routing, so it never sees the
        # path Starlette would canonicalise: without it, `/v1/nodes/register/`
        # misses the table and falls back to the 5 MB global cap.
        path = request.scope["path"].rstrip("/")
        path_limit = self._limits.get(path)
        limit = path_limit if path_limit is not None else self._detail_limits.get(path, _MAX_BODY_BYTES)
        cl = request.headers.get("content-length")
        if cl and int(cl) > limit:
            body = (
                {"detail": f"Request body too large (max {limit} bytes)"}
                if path_limit is None
                else {"error": "too_large"}
            )
            return JSONResponse(status_code=413, content=body)
        return await call_next(request)


# The description is where the node API's cross-cutting policy lives — the error
# taxonomy, and the `x-retry` / `x-terminal` vocabulary the per-response
# annotations use. It is carried into the published node contract by
# scripts/generate_openapi.py, so there is one copy of it rather than a document
# beside the schema that can disagree with the routes. See routes/nodes.py.
app = FastAPI(
    title="retina-server API",
    description=API_DESCRIPTION,
    openapi_tags=NODE_API_TAGS,
    lifespan=lifespan,
    # The defaults would publish every route, admin and test included; the
    # public document and the whole one are served by routes/reference.py.
    openapi_url=None,
)


@app.exception_handler(publication.PublicationUnavailable)
async def publication_unavailable_handler(request: Request, exc: publication.PublicationUnavailable):
    return JSONResponse(
        status_code=503,
        content={"detail": "Publication policy is temporarily unavailable"},
        headers={"Retry-After": "5"},
    )


app.add_middleware(
    LimitUploadSize,
    limits=NODE_BODY_LIMITS,
    detail_limits={"/api/custody/chain-entry": CUSTODY_CHAIN_ENTRY_MAX_BODY_BYTES},
)

app.add_middleware(
    CORSMiddleware,
    # parse_comma_list rather than a bare split: a trailing comma or a space
    # after a separator would otherwise yield an empty or padded origin, which
    # matches no real Origin header, so an origin the operator believed they
    # had allowed is refused with nothing logged.
    allow_origins=list(
        parse_comma_list(
            os.getenv(
                "CORS_ORIGINS",
                "http://localhost:5173,http://localhost:3000,http://localhost:5174,"
                # Production's names only. Every deployed environment sets
                # CORS_ORIGINS explicitly, so a staging or test name here would
                # only widen what a process falling back to this default trusts.
                "https://retina.fm,https://api.retina.fm,https://app.retina.fm,"
                "https://admin.retina.fm,https://towers.retina.fm",
            )
        )
    ),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-API-Key"],
    max_age=3600,
)

# ── Mount all routers ─────────────────────────────────────────────────────────
for router in (
    health_router,
    stats_router,
    radar_router,
    map_nodes_router,
    analytics_router,
    streaming_router,
    archive_router,
    test_router,
    custody_router,
    auth_router,
    api_keys_router,
    account_router,
    owner_router,
    anomaly_alerts_router,
    sky_aircraft_router,
    sky_objects_router,
    admin_router,
    admin_access_router,
    admin_infrastructure_router,
    admin_polled_radars_router,
    admin_desktops_router,
    polled_radar_registration_router,
    link_router,
    output_router,
    data_v1_router,
    data_stream_router,
    nodes_router,
    mender_sync_router,
    fleet_mender_sync_router,
    reference_router,
    well_known_router,
):
    app.include_router(router)

# The map's archive reads, each spending the caller's single per-address budget
# and refused with a 429 past it (services/archive_rate_limit.py). The Data
# Explorer's archive_router stays out: its scans and download scripts read in
# bursts, and nginx's per-IP zone bounds them.
for router in (tracks_archive_router, detections_archive_router, adsb_archive_router):
    app.include_router(router, dependencies=[Depends(limit_archive_read)], responses=RATE_LIMITED_RESPONSES)

# Scoped to /v1/nodes, and delegating to FastAPI's own handlers everywhere else:
# the node API answers in its own error taxonomy, and the rest of this API's
# callers parse the framework's shape. See routes/nodes.py.
install_error_handlers(app)

# Simulation ingest is a WRITE path (state.adsb_aircraft /
# ground_truth_trails) that only the synthetic fleet uses, so a deployment that
# runs no fleet should not carry it. The rule lives beside the router it gates;
# the test droplet sets the flag, staging and production do not.
# Production's registry mirror lands here; production itself never takes one.
if registry_receiving_enabled(os.environ):
    app.include_router(registry_sync_router)

if synthetic_fleet_enabled(os.environ):
    app.include_router(sim_ingest_router)
else:
    logging.info("Simulation ingest endpoints not mounted (SYNTHETIC_FLEET_ENABLED is not 1)")
