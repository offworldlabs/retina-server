"""Vulture dead-code whitelist.

Every name listed here is referenced dynamically — by FastAPI routing
machinery, Pydantic deserialization, Starlette middleware protocol, or by
tests that exercise the public API.  The gate runs with --min-confidence 60
so these suppressions are necessary to avoid false positives.

Add a name here only when you are certain it is NOT dead code but vulture
cannot see the usage statically.  Real dead code should be deleted, not
whitelisted.
"""
# ruff: noqa: B018, F821
# B018 — intentional bare-name expressions; this is how vulture whitelists work.
# F821 — names are defined in other modules; this file is only read by vulture.


# ── A note on discipline ──────────────────────────────────────────────────────
# (The "intentional named literals for future wiring" that used to sit here
# were dead config laundered through this whitelist — deleted, per this
# file's own preamble.  ANALYTICS_REFRESH_INTERVAL_S is now wired;
# ASSOC_MIN_INTERVAL_S is passed by core/state.)

# ── pipeline/passive_radar.py ─────────────────────────────────────────────────

# EventWriter public API — tested in tests/test_pipeline.py

# Track / Pipeline attributes SET internally; may be read by external
# inspection tools, serialisers, or future instrumentation.
_.last_update_ms
_._frame_count

# geo_config fields — SET on the retina_geolocator SolverConfig object;
# retina_geolocator reads them during solve_track().
_.velocity_bounds
_.initial_altitude_m

# ── Pydantic v2 model config ──────────────────────────────────────────────────

# model_config is consumed by Pydantic internals; vulture cannot see this.
_.model_config

# ── ASGI / Starlette middleware ───────────────────────────────────────────────

# dispatch() is the required override entry-point for BaseHTTPMiddleware.
_.dispatch

# ── services/storage.py ───────────────────────────────────────────────────────

# `tag` is a keyword-only parameter on archive_detections(); kept for
# callsite compatibility with callers that pass tag= explicitly.
tag

# ── core/users.py ─────────────────────────────────────────────────────────────

# Registered with SQLAlchemy via @event.listens_for(engine.sync_engine, "connect").
# Vulture doesn't follow the decorator's dynamic dispatch.
_set_sqlite_pragmas

# Legacy columns, still mapped so the model matches the migrated schema and the
# previous release's model keeps selecting them if a deploy rolls back without
# a downgrade. Nothing reads them; the follow-up that drops the legacy cookie
# path drops them too.
_.hashed_password
_.avatar
_.provider

# ── core/api_access.py ────────────────────────────────────────────────────────

# Mapped so the model matches the migrated schema; the key service reads it.
_.secret_hash

# ── core/timestamps.py ────────────────────────────────────────────────────────

# TypeDecorator's contract: SQLAlchemy reads `impl` and `cache_ok` off the class
# and calls the two process_* hooks on every bind and every row it reads.
_.impl
_.cache_ok
_.process_bind_param
_.process_result_value

# ── migrations/env.py ─────────────────────────────────────────────────────────

# The same @event.listens_for dispatch as _set_sqlite_pragmas above, on the
# engine Alembic runs migrations through. That engine takes the application's
# lock tolerance but deliberately not its foreign-key pragma, so it registers
# its own listener rather than reusing core.users'.
_set_busy_timeout

# ── services/tasks/solver.py ──────────────────────────────────────────────────

# Public alias consumed by scripts/association_bench.py (scripts/ is excluded
# from the vulture scan) — the bench resolves chi2 through the worker's own
# code path rather than a copy.
resolve_n2_chi2

# ── services/compaction.py ────────────────────────────────────────────────────

# Called by scripts/compact_offloaded_days.py (scripts/ is excluded from the
# vulture scan) to record an upload before it starts.
write_pending

# ── routes/node_schemas.py ──────────────────────────────────────────────────

# Pydantic model fields, read by Pydantic's own validation and serialisation
# rather than by any attribute access vulture can trace. These are the wire
# contract at contracts/nodes-v1.openapi.yaml expressed in Python: a field
# deleted because it looks unreferenced is a field the node sends and the
# server then rejects. The handlers that read them land with 86cb2cy3v.
#
# Only the names not already listed above appear here, and only those the five
# endpoints' request and response bodies actually carry.
remote_management
server_time
seq
accepted
config_stale
streaming_allowed
# Carried by both HeartbeatResponse and ContactResponse, which is what puts
# them here: a field one model declares alone is traced through the keyword
# argument that fills it, and a name two models declare is not.
claim_state
claim_email
claim_undeliverable
disk_free_mb
temp_c
blah2
owl_os
retina_node
blah2_image
uptime_s
detail
# Track fields a 1.6.0 node sends and nothing on the server reads yet.
n_associated
interference_fraction
# The model hooks are called by Pydantic during validation and serialisation,
# through the decorator rather than from a call site.
_arrays_are_parallel
_tracks_name_this_frames_detections
_omit_absent_detail

# ── core/fleet_mender.py, services/fleet_mender.py ──────────────────────────
# FleetMenderDevice's columns, and the keys of a posted device that share
# their names: pydantic fills the keys, and services.fleet_mender sets and
# reads the columns by name (setattr over _values, getattr over the table's
# columns), so no attribute access names them.
_.last_checkin_at
_.mender_client
_.last_deployment_name
_.last_deployment_artifact
_.last_failure_name
_.last_failure_artifact
_.last_failure_at

# ── routes/mender_sync.py ───────────────────────────────────────────────────

# The snapshot body's validator, called by Pydantic through its decorator.
_aware_and_not_ahead_of_the_server

# ── routes/admin.py ─────────────────────────────────────────────────────────

# Leaderboard response fields, set by keyword and read only by Pydantic's
# serialisation. Each is a key the route publishes; see PublicLeaderboardRow.
availability_7d
avg_snr
trust_score
online
miss_rate
rank_status
system_constant_db
system_constant_sigma_db
system_constant_bound
range_50pct_km
range_50pct_bound
leaderboard

# ── core/nodes.py ───────────────────────────────────────────────────────────

# SQLAlchemy's declarative mapper reads these class-level attributes to build
# the table metadata; that metadata is what create_all and the autogenerate
# comparison in migrations/env.py both consume, so vulture cannot see the
# usage statically. These are columns of a table that already exists, not
# speculative config kept alive through this file. The consumers (token
# minting, node registration, the config endpoint) land in later tickets.
NODE_STATUSES
node_ref
board_model
licence_version
licence_accepted_at
remote_management_version
remote_management_accepted_at
publication_version
publication_chosen_at
first_seen_at
rx_alt_ft
tx_alt_ft
tx_callsign
superseded_at
token_hash
issued_at
revoked_at
revoked_reason
last_used_at
# node_reregister_approvals' record of who allowed or cancelled: written, read
# by nobody in code.
_.granted_by
_.cancelled_by

# ── migrations/versions/*.py ──────────────────────────────────────────────

# Alembic loads each revision module by file path at runtime and reads these
# module-level names and the two functions reflectively (revision identity,
# chain order, upgrade/downgrade direction); nothing in the tree references
# them statically. Vulture whitelists match by name rather than by file, so
# these entries also cover every revision added in future, and the alternative
# is a whitelist entry per migration file, forever.
revision
down_revision
branch_labels
depends_on
upgrade
downgrade
# rollback_safety is read by deploy/classify-migration-gap.py via regex to
# determine whether a rollback across this revision is safe to serve.
rollback_safety


# Module-level counter incremented only through the string-keyed
# state.bump_counter("adsb_seed_frames_autotagged") in
# services/frame_processor.py, which vulture cannot resolve to this name.
adsb_seed_frames_autotagged

# Same string-keyed bump_counter shape, from services/known_claiming.py and
# frame_processor's binding-mode block.
known_claims_made
known_claim_contentions
known_claims_bound
known_claims_visibility_rejects
known_claims_world_rejects

# Same string-keyed bump_counter shape, from services/known_claiming.py's
# calibration rule (the five rejects are bumped through an f-string, which
# vulture cannot resolve at all).
calibration_points_recorded
calibration_claims_rejected_hold
calibration_claims_rejected_stale_fix
calibration_claims_rejected_residual
calibration_claims_rejected_contested
calibration_claims_rejected_immature

# Same string-keyed bump_counter shape, from routes/sim_ingest.py's
# transponder-hex gate on /api/sim/adsb/push.
sim_adsb_push_rejected_hex

# Dark-follow ineligibility counters (services/dark_follow.py _build_targets),
# bumped by name through state.bump_counter like the rest of the funnel.
# vulture flags only these two of the seven because the other names also
# appear as substrings of read sites; the reason is the same for all seven.
dark_follow_inelig_min_solves
dark_follow_inelig_min_nodes


# ── Framework attributes (previously CI --ignore-names) ───────────────────────
# Moved out of the vulture invocation so the reason lives with the name.
# `model_config` is the pydantic v2 class-level config attribute, read by
# pydantic itself. `dispatch` is the Starlette BaseHTTPMiddleware hook, called
# by the middleware stack. Neither has a call site in our code.
model_config
_.dispatch


# ── services/registry_mirror.py ───────────────────────────────────────────────
# The receiver engine's listeners. `_begin` is called by SQLAlchemy's "begin"
# event, and `isolation_level` is read by the sqlite3 driver, which stops
# emitting its own BEGIN so the listener's BEGIN IMMEDIATE is the one that runs.
_begin
_.isolation_level


# ── core/data_access.py ───────────────────────────────────────────────────────
# The data-access gate's name for how often an open stream re-checks its caller.
RECHECK_INTERVAL_S


# ── routes/data_v1.py ─────────────────────────────────────────────────────────
# `multinode` is a field of the readsb row models that only the API reference
# reads.
multinode


# ── routes/openapi_documents.py ───────────────────────────────────────────────
# Called by scripts/generate_openapi.py (scripts/ is excluded from the vulture
# scan) to build the keyed data API's contract.
data_contract


# ── config/aircraft_classes.py ────────────────────────────────────────────────
# The class names; the per-class performance tables will read them.
CLASSES


# ── services/performance_job.py ───────────────────────────────────────────────
# sqlite3's own attribute, so the registry's rows read by column name.
_.row_factory


# ── config/constants.py ───────────────────────────────────────────────────────
# Read by scripts/node_performance.py (scripts/ is excluded from the vulture
# scan), which hands the job its tower-finder address.
_.tower_finder_url


# ── services/performance_predict.py ───────────────────────────────────────────
# Called by scripts/node_performance.py (scripts/ is excluded from the vulture
# scan) to name the descriptors a prediction can't read as a known value.
unused


# ── routes/admin.py ───────────────────────────────────────────────────────────
# FleetDataUpdate's fields: pydantic fills them from the request body, and the
# route reads them all at once through model_dump.
_.system_name
_.note
_.connection
_.ram_gb
_.est_power_w
_.country
_.city
_.follow_up


# ── routes/auth.py ────────────────────────────────────────────────────────────
# SignedIn documents the sign-in answer for generated client types; the route
# returns its JSONResponse as built, so nothing reads the field by name.
session_token


# ── routes/owner.py ───────────────────────────────────────────────────────────
# NotificationSettings.push_enabled is set by keyword in the notification
# settings route and read only when the response model is serialised.
push_enabled


# ── core/anomaly_alerts.py ────────────────────────────────────────────────────
# AnomalyAlert.first_range_m is written with the rest of the first sighting
# (time, azimuth, elevation, range) when the alert row is claimed; only the
# angles are read back, for the push text.
_.first_range_m


# ── routes/anomaly_alerts.py ──────────────────────────────────────────────────
# AnomalyAlertSettings.available is set by keyword and read only when the
# response is serialised.
available


# ── clients/celestrak.py ──────────────────────────────────────────────────────
# SatelliteElements' fields: filled by validation from CelesTrak's CSV header and
# written out by serialisation in GET /api/auth/me/sky/satellites, under the OMM
# key names the app's satellite.js reads, so nothing names them in Python.
OBJECT_NAME
OBJECT_ID
EPOCH
MEAN_MOTION
ECCENTRICITY
INCLINATION
RA_OF_ASC_NODE
ARG_OF_PERICENTER
MEAN_ANOMALY
EPHEMERIS_TYPE
CLASSIFICATION_TYPE
NORAD_CAT_ID
ELEMENT_SET_NO
REV_AT_EPOCH
BSTAR
MEAN_MOTION_DOT
MEAN_MOTION_DDOT


# ── services/sky_balloons.py ──────────────────────────────────────────────────
# Balloon and SkyBalloonsAnswer fields: filled from the feed's telemetry and
# written out by serialisation in POST /api/auth/me/sky/balloons, under the key
# names the app reads, so nothing names them in Python.
vel_v_ms
vel_h_ms
attribution


# ── clients/launch_library.py ─────────────────────────────────────────────────
# Launch fields: filled from Launch Library 2's pad block and written out by
# serialisation in GET /api/auth/me/sky/launches, under the key names the app
# reads, so nothing names them in Python.
pad_name
pad_lat
pad_lon
location_name


# ── core/node_links.py, services/desktops.py, routes/node_schemas.py ──────────
# The link tables and models land one commit ahead of the routes that use them.
# This block goes with those routes.
PENDING_S
APPROVED_S
DENIED
REGISTERED
_.user_code_hash
_.app_version
_.source_hash
new_device_code
same_network
LinkStartRequest
machine_id
LinkStartResponse
device_code
user_code
verification_uri
verification_uri_complete
LinkPollRequest
LinkPollResponse
LinkRegisterRequest
LinkRegisterResponse
MAX_DESKTOPS_PER_ACCOUNT
_.released_owned_since


# ── core/nodes.py, ProbationEvidence ──────────────────────────────────────────
# Columns the evidence for polled radars and desktops is written to and read
# from. This block goes with the code that does it.
_.minutes_online
_.chance_matches
_.delay_error_sum
_.delay_error_sq_sum
_.doppler_error_sum
_.doppler_error_sq_sum
_.delay_histogram
_.doppler_histogram
_.wide_delay_histogram
