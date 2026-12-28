# Detection Pipeline

The core processing chain that takes raw detection frames from nodes and produces
positioned aircraft in the output feed.

---

## Overview

```
TCP frame (node)
    │
    ├─ ADS-B fast-path → state.adsb_aircraft (immediate, no queuing)
    │
    └─ frame queue (asyncio, capacity 10 000, sharded: crc32(node_id) % FRAME_WORKERS)
           │
           └─ FRAME_WORKERS workers, one per shard → thread pool
                  │
                  ├─ PassiveRadarPipeline.process_frame()
                  │       ├─ Tracker.process_frame()  (Kalman + GNN)
                  │       └─ _run_geolocation()        (LM solver)
                  │
                  ├─ node_associator.submit_frame()    (cross-node correlation)
                  │
                  └─ state.node_analytics.record_detection_frame()

Aircraft flush task (1 Hz)
    └─ build_combined_aircraft_json()
           ├─ single-node geolocated tracks
           ├─ multi-node solved tracks
           ├─ ADS-B aircraft
           └─ detection arcs (promoted tracks, no ADS-B)
                  │
                  └─ broadcast to WebSocket clients + write aircraft.json
```

---

## 1. TCP Frame Ingestion

Each node maintains a persistent TCP connection to the server on port 3012.
Frames arrive as newline-delimited JSON and go through a handshake sequence:

```
HELLO  →  CONFIG (node sends its geometry/freq config)
       ←  CONFIG_ACK (server confirms, assigns node_id)

DETECTION  →  (streams indefinitely, one frame per interval)
HEARTBEAT  →  (every 60 s when no detections)
```

On receipt the server does two things in parallel:

1. **ADS-B fast-path**: if the frame contains an `adsb` array, every entry is
   written directly into `state.adsb_aircraft` before the frame touches any
   queue. This keeps the ADS-B map current even if the frame queue is saturated.

2. **Frame queue**: the frame is enqueued for CPU-bound processing by the
   `FRAME_WORKERS` thread pool. `FRAME_WORKERS=8` on the production server.

   The queue is sharded by node: a frame goes to shard
   `crc32(node_id) % FRAME_WORKERS`, and each worker drains exactly one shard,
   awaiting one frame's executor call before it takes the next. So a node's
   frames are processed one at a time and in arrival order, while frames from
   nodes on other shards run in parallel. This is not a tuning choice: the
   per-node `Tracker` has no locking, and while every worker drained one shared
   queue two frames from the same node could mutate the same track list from two
   threads — an `IndexError` out of `_associate` (frame dropped), or, silently,
   out-of-order Kalman predict/update pairs. `FRAME_WORKERS=1` is a single shard
   and therefore a plain FIFO. Depth (`frame_queue_depth`,
   `frame_queue_saturated`) counts every shard, and the capacity of 10 000 is
   the budget for the queue as a whole.

   The cost of the mapping is that two busy nodes can land on one shard while
   another shard idles, so raise `FRAME_WORKERS` rather than expecting perfect
   balance from a fleet smaller than the worker count.

---

## 2. Kalman Tracker (retina-tracker)

Each node has its own `PassiveRadarPipeline` instance, and inside it a private
`Tracker` instance running standard M-of-N Kalman + GNN association.

**State vector**: `[delay_µs, doppler_Hz]` — the two bistatic observables.

**GNN (Global Nearest Neighbour) association**:
- Predicts each track one step forward with its Kalman filter.
- Builds a cost matrix using Mahalanobis distance as the gating metric.
- Solves the assignment with `scipy.optimize.linear_sum_assignment` (Hungarian).
- SNR-weights costs so high-SNR detections are preferred.
- ADS-B-initialized tracks get a 20% cost bonus to keep them associated.

**Track states** (following blah2 architecture):

| State | Meaning |
|-------|---------|
| `TENTATIVE` | Newly created, not yet confirmed |
| `ASSOCIATED` | Has received at least one update |
| `ACTIVE` | Promoted via M-of-N; assigned a track ID |
| `COASTING` | Missed last frame; gate expands to recover |

**M-of-N promotion**: a track is promoted from `TENTATIVE` to `ACTIVE` once
`n_associated >= M_THRESHOLD` (default 4) within an N-frame window (default 6).
Only at this point does it receive a stable `track_id` and get emitted to the
event writer for geolocation.

**Tracklet stitching**: when a new detection falls within
`TRACKLET_MAX_DELAY_RESIDUAL` and `TRACKLET_MAX_DOPPLER_RESIDUAL` of a recently
deleted track, it's linked rather than spawning a new hypothesis.

**Node tracks.** A node running its own tracker sends its confirmed tracks on
the detection frame (node API 1.6.0), each naming the detection it took by
index. `services/node_tracks.py` files them into a per-node store, building a
20-point window per track from the frame as the node sent it rather than the
known lane's renumbered copy. With `NODE_TRACKS_MODE=live`, a node's first
tracked frame replaces its pipeline's `Tracker` with a `NodeTracker`:
`tracker.tracks` becomes the node's open tracks, with ids namespaced
`node:run:id`, and a track that took a detection emits the same event this
tracker would. Everything downstream reads the node's tracks unchanged. With the
default `off`, the tracks are filed and nothing reads them.

A node's tracker also keeps the detections that the known lane and dark
following claim, which in binding mode never reach this tracker. A `NodeTracker`
therefore presents each track only from the hits after its newest claimed one,
and leaves it out until it has one: to the dark lane, a claim breaks the track.
A hit that no lane claims reaches the dark lane whatever hex its track carries.
The track's `adsb_hex` goes with it only where a hit since the newest claim was
tagged with that hex, because a tracker keeps its hex after a track swaps onto
an untagged target.

---

## 3. Geolocation (retina-geolocator, LM solver)

After each tracker frame, `_run_geolocation()` asks the event writer which
tracks have new data, then runs the Levenberg–Marquardt solver on each.

**Inputs**: a window of the last 20 detections in `{timestamp, delay_µs, doppler_Hz, snr}` form.
At least 3 detections are required before the solver is called.

**Initial guess**: `select_initial_guess()` uses the bistatic geometry to
enumerate candidate positions along the ellipsoid and picks the one whose
predicted delay/doppler best fits the most recent measurements. On subsequent
frames the previous solution is used as the warm-start (temporal continuity).

**Solver output** (`solve_track()`):
- 6-element state vector: `[east_km, north_km, up_km, vel_east, vel_north, vel_up]`
  all in km / km·s⁻¹, ENU relative to the receiver.
- RMS residuals for delay and Doppler.
- `success: bool` — false if the LM solver diverged or hit iteration limits.

The ENU solution is converted to WGS-84 `(lat, lon, alt_m)` via
`Geometry.ecef2lla` for output.

**Target classification** (per-node):
- `aircraft` — default; also auto-assigned when speed > 60 m/s or alt > 600 m.
- `drone` — speed ≤ 60 m/s and alt ≤ 600 m when `target_profile = "auto"`.
- `drone` profile nodes constrain the initial altitude guess and solver bounds
  for better convergence on slow, low targets.

---

## 4. Multi-Node Solver

Tracks from different nodes seeing the same target can be combined for a
tighter position fix. Association is **track-level**: each node's confirmed
tracklets (not raw detections) are submitted to the `InterNodeAssociator`
(`retina_analytics.association`), which pairs them across nodes on predicted
delay/Doppler consistency inside precomputed overlap zones, with one-to-one
χ² assignment. Candidate pairs go to the `solver_queue` for the LM multinode
solve (run in a process pool; `retina-geolocator.solve_multinode`, which also
reports per-solve east/north position covariance).

**Top-down claiming** (`ASSOC_CLAIM_MODE`, active on staging): after the
pairing round, established multi-node global tracks predict their expected
delay/Doppler at each node and *claim* matching tracklets directly — matched
tracklets are excluded from fresh pairing and emitted as anchored solver
inputs. This cuts track fragmentation (one stable key per object instead of a
new key per pairing) and recovers solves the bottom-up round would miss.

**Publication gates**, in order, for a converged solve:

- **rms residual / χ² trimming** — contaminated contributing nodes are
  trimmed and the solve retried before rejection.
- **beam/FOV gate** — each contributing node's solution bearing/range must be
  consistent with where that node can see. Under `FOV_MODE=active` this is
  the node's *learned* empirical FOV (section 7); n=2 uses the FOV alone,
  n≥3 uses it widen-only alongside the theoretical range rule.
- **displacement gate + n=2 confirmation** — an n=2 pairing publishes only
  after a constant-velocity fit over its observation window justifies it
  (5 unknowns vs 4 residuals means the residual gates cannot discriminate at
  n=2 on their own).
- **consensus** (`SOLVER_CONSENSUS_MODE`, active on staging) — a
  pairwise-intersection hypothesis stage refines n≥3 solves.

**Delay-and-Doppler cross-check** (`SOLVER_CROSSCHECK_MODE`, `shadow` on the
test droplet, off elsewhere): association pairs tracks across nodes on delay
alone, so a candidate often carries a node that is tracking a different
aircraft. Before the solve, this stage enumerates the positions each pair of
the candidate's nodes allows and keeps the largest set of nodes whose delays
fit one position and whose Dopplers fit one near-level velocity there;
measurements from the candidate's pool vote and can join the set. It is not a
gate. Its verdict is recorded as `crosscheck_meta` on the solve-history record
(`/api/test/mlat-history`) and summarised in the `crosscheck` block of
`/api/test/solver-stats`, and the solve and every gate above see the candidate
as it arrived. See [`solverflow.md`](solverflow.md) §5.

**Identity**: `multinode_key_decision` keys the published track, preferring
the anchor key of the claiming global track (mn-dark keys for targets with no
ADS-B seed) so repeated solves of one object share one identity. Display
positions are smoothed per key (`TRACK_SMOOTHER=kf|ewma|off`, default `kf` —
a CV Kalman filter; `ewma` is the env-only rollback).

Multi-node solved aircraft appear in the output with `type = "multinode_solve"`,
`n_nodes` set, and `contributing_node_refs` listed. No ambiguity arc is emitted
for these since the position is precisely known.

---

## 5. ADS-B Integration

Nodes can piggyback ADS-B data on their detection frames (embedded in the
`adsb` field). The simulation fleet does this for all aircraft that have
`has_adsb = True`.

When a geolocated track has an `adsb_hex` and there's a fresh ADS-B fix in
`state.adsb_aircraft`:
- The displayed position is dead-reckoned from the ADS-B fix rather than
  taken from the LM solver. This is more accurate and smoother.
- `position_source` is set to `"adsb_associated"`.
- No ambiguity arc is emitted — the position is already known precisely.

ADS-B entries expire 60 s after the position was *captured*, which is the
timestamp on the frame that carried it rather than the moment the backend
stored it. The two differ under queue backlog, and it is the capture time that
the staleness gates need. Where a frame carries no usable timestamp, receipt
time stands in and `adsb_capture_ts_fallback` counts it. The bound is
asymmetric: a frame may be `ADSB_CAPTURE_MAX_SKEW_S` behind server time,
because backlog makes that honest, but only `ADSB_CAPTURE_MAX_LEAD_S` ahead,
because a stamp in the future is never stale to any gate. After expiry the
aircraft falls back to the solver position.

Records also carry `recv_ms`, the server clock at the moment the position was
stored. Rules that compare a fix against another server-stamped event need
that one: `record_adsb_calibration` bounds the fix against the node's last
detection, and comparing a node-clock stamp against a server-clock one would
make that an NTP test rather than a co-timing test. Writes are guarded so a
replayed or backlogged frame cannot walk `last_seen_ms` backwards.

External truth (`state.external_adsb_cache`, polled from adsb.lol) is stamped
the same way, from each feed's own position time. `AdsbLolClient` resolves
tar1090's `seen_pos` against its own fetch and publishes an absolute
`captured_at`, so a row it serves again from its last-good cache during an
outage keeps its real age. Entries stay servable for `EXTERNAL_ADSB_MAX_AGE_S`
and are therefore tens of seconds old by construction, so the tighter gates
refuse them, calibration's 10 s among them. Consumers scoring solves against
them apply `EXTERNAL_TRUTH_MAX_AGE_S` instead, which is tighter again.

A real node that sends no ADS-B of its own gets claim candidates from
adsb-service instead, where `ADSB_FALLBACK_ENABLED=1`.
`services/tasks/adsb_fallback.py` polls its ADSBHub traffic at adsb.retina.fm
every `ADSB_FALLBACK_INTERVAL_S` over the regions the connected real nodes
occupy, into `state.adsb_fallback`, world `real`, each region's answer under
its lattice cell. Each row is dated from its `seen_pos` against the answer's own
`now`, never from the poll, so calibration's 10 s limit judges its real age.
Requests are spaced to the service's 2 per second, and a cycle cut short by the
interval or a 429 logs the regions it left unasked, and the next cycle starts
with them. Claiming reads the store through `state._adsb_for_seeding(rx)`,
which offers a node its own region's answer alone (the region covers the node's
detection range, so no other holds an aircraft it can see) and lets a node's own
fix for a hex stand unless the polled one is more than
`ADSB_NODE_FIX_PRECEDENCE_S` newer. The associator's seed round and the frame
processor's auto-tagging read every region's through the same snapshot where
`ADSB_SEED_MODE` switches them on. The feed and `fresh_adsb` never see it.

### Sky aircraft for the app

`POST /api/auth/me/sky/aircraft` takes `{"lat", "lon"}` as JSON from a signed-in
app account (a cookie or bearer session, as the other `/api/auth/me/*` routes).
It is a POST so the account's position never lands in a URL, an nginx access log
or a proxy log. A bad body gets a 422 whose detail names the field, never the value.

The answer is always 200 for a valid request:
`{"available", "stale", "age_s", "range_km", "aircraft"}`. Each aircraft carries
`hex`, `callsign`, `registration`, `type`, `lat`, `lon`, `altitude_m` (barometric
altitude, feet times 0.3048), `ground_speed_ms` (knots times 0.514444),
`track_deg`, `vertical_rate_ms` (feet per minute times 0.00508, null when the
source row has none), `position_age_s` (age at answer time), `azimuth_deg` (0 to
360 from true north, clockwise), `elevation_deg` and `range_m` (slant). The list
holds only aircraft above the horizon (`elevation_deg >= 0`) and within
`SKY_AIRCRAFT_RANGE_KM`, nearest first by `range_m`. With the flag off, or with
no data inside the stale bound, the answer is `available: false`,
`stale: false`, `age_s: null`, an empty list and the range setting: one code path
in the app. `registration`, `type` and `vertical_rate_ms` are null where the
source row lacks them. `ground_speed_ms` is null where the row has no usable
speed (absent, or outside 0 to 2000 knots) and `track_deg` where it has no
usable heading (absent, or outside 0 to 360 degrees); each is judged on its
own, so a row with only one of them reports that one.

Requests snap to a 50 km cell. One cached answer per cell is filtered for each
request, and the upstream query is the cell centre with a radius that covers the
cell plus the range setting (capped at 250 nm). A cell older than
`SKY_AIRCRAFT_REFRESH_S` is fetched on demand: concurrent requests for it wait on
one fetch (single flight), and no background task runs in any mode. A fetch has
an overall deadline of 10 s (`SKY_FETCH_DEADLINE_S`). At most 128 cells are kept
(least recently used out first). An entry past the stale bound is dropped when
its own cell is asked again and whenever any other cell is stored.

A signed-in account can post any place, and each new 50 km cell costs one
upstream request. So a cell with no cache entry yet also spends one token from a
small cold-cell budget of 0.5 a second, burst 3. A new cell the budget refuses
answers unavailable at once, with no upstream request and no cache entry. A cell
that has an entry never spends it. The cap is global, one pool for all accounts.
Its limit: a few accounts asking for many new places can use it up and delay
other users' first request in a new place until it refills. A cell that is
already cached and the poller are not affected. A new cell is also asked of the
upstream budget below before it spends a token: when that budget would refuse
it, the request answers unavailable and the cold-cell budget keeps its token.

adsb-service allows 2 requests a second per address. `AdsbServiceClient` holds
one process-wide limit (1.7 a second sustained, burst 6) and a penalty gate: a
429 refuses every caller until its `Retry-After` has passed (capped at 60 s).
The fallback poller, which is unchanged, and the sky cache both go through that
client, so they share it. The poller keeps its pace and queues on the bucket as
before. The sky draws only on the tokens the bucket holds above a reserve of 3
and never queues, so it gets what the poller leaves: with a poller busy over
many regions the sky is refused and answers stale or unavailable. The synthetic
fleet runs its own client in another process; it is not metered by this limit,
and the headroom below 2 a second is for it. When a refresh fails (429, timeout,
5xx, bad JSON) the cell is not retried before its next refresh time, and its
last rows are served with `stale: true` while they are within
`SKY_AIRCRAFT_STALE_MAX_S`, then the answer is unavailable.

The position is read from the request body only: never stored, never logged,
never in a cache key finer than the cell. A refresh logs one DEBUG line with the
number of aircraft and of cells cached, and a refused new cell one DEBUG line
with the cells cached. A failed refresh logs one WARNING with the exception
class and the number of cells cached; a refresh refused by the local budget or
by a 429 logs that line at DEBUG instead. Nothing above DEBUG is logged per
request. The cache is shared by every account in a cell, so `age_s` and a jump
in `position_age_s` show that someone in the same 50 km cell asked in the last
few seconds; they carry no identity and no position finer than the cell.

| Setting | Default | Bounds |
|---|---|---|
| `SKY_AIRCRAFT_ENABLED` | off | exactly `1` turns it on |
| `SKY_AIRCRAFT_RANGE_KM` | 100 | 10 to 300 |
| `SKY_AIRCRAFT_REFRESH_S` | 5 | 2 to 30 |
| `SKY_AIRCRAFT_STALE_MAX_S` | 60 | 10 to 300 |
| `SKY_AIRCRAFT_RATE_PER_MIN` | 60 per account | 6 to 600 |
| `ADSB_SERVICE_URL` | the real adsb-service | an http or https URL |

A bad value falls back to the default with a warning that names the variable
and not its value. The flag is `SKY_AIRCRAFT_ENABLED=0` in `docker-compose.yml`
and in every `deploy/env.*.example`. It is turned on through the repo-root `.env`
that the deploy copies from `deploy/env.*.example`: the `environment:` entry in
`docker-compose.yml` takes precedence over `backend/.env`, so a
`SKY_AIRCRAFT_ENABLED` in `backend/.env` has no effect in a container (it works
in a local venv run). The range, refresh and stale settings are read when a
request comes in, after `backend/.env` has been loaded; editing that file still
needs a restart, and a container needs its env file changed and a restart. Over
`SKY_AIRCRAFT_RATE_PER_MIN` an account gets a 429 with `Retry-After`; it is not
counted while the flag is off. nginx serves the route from its own
`location /api/auth/me/sky` on the `api` zone (30r/s burst 60), since a
carrier-NAT address shared by many phones polling every few seconds would trip
the `session` zone (5r/s burst 20) first.

The look is computed with the observer at height 0 m, the barometric altitude
taken as the WGS84 ellipsoid height (geoid and pressure offsets are ignored) and
no atmospheric refraction.

### Sky satellites for the app

`GET /api/auth/me/sky/satellites` answers a signed-in app account (the account
cookie, as the aircraft route). It carries no position: the app computes where
each satellite is. The answer is
`{"available", "stale", "fetched_at", "source": "CelesTrak", "satellites"}`.
`fetched_at` is ISO 8601 UTC to the second, with a `Z`. Each entry is an OMM
element set with CelesTrak's `FORMAT=json` keys and types, as they are, so
`satellite.js` reads it without conversion (`OBJECT_NAME`, `OBJECT_ID`, `EPOCH`,
`MEAN_MOTION`, `ECCENTRICITY`, `INCLINATION`, `RA_OF_ASC_NODE`,
`ARG_OF_PERICENTER`, `MEAN_ANOMALY`, `EPHEMERIS_TYPE`, `CLASSIFICATION_TYPE`,
`NORAD_CAT_ID`, `ELEMENT_SET_NO`, `REV_AT_EPOCH`, `BSTAR`, `MEAN_MOTION_DOT`,
`MEAN_MOTION_DDOT`).

`stale` is true when the stored copy is older than 4 h. `available` is false when
nothing is stored, when the copy is older than 7 days, or when the flag is off.
With the flag off the answer is 200 `{available: false, stale: false,
fetched_at: null, source: "CelesTrak", satellites: []}`, and the route touches
neither CelesTrak, the database nor the rate limit. A row that fails to parse is
dropped; only the count of dropped rows is logged.

CelesTrak's rules are in https://celestrak.org/usage-policy.php and
https://celestrak.org/NORAD/documentation/gp-data-formats.php: download only what
is needed, when it is needed, once per update. GP data updates every 2 hours, and
a second download of the same query inside that window gets a 403. The server
sends one query, `GROUP=visual&FORMAT=csv`, with gzip. `FORMAT=csv` is about a
third of the size of `json`, and TLE is not used (its 5-digit catalogue numbers
ran out).

- A fetch happens only on demand, when an app request finds the stored copy due.
  No timer runs.
- At most one fetch per 2 h + 60 s.
- After a non-200 there is no new attempt for 2 h on a 403, 404, 301 or any other
  answer that is neither a 200 nor a 5xx, and for 15 min on a 5xx, a timeout or
  a network error. A fetch whose process died half way is retried after 15 min,
  like a timeout.
- A 200 whose body yields no element set keeps the stored copy and waits 2 h + 60 s,
  like a success.
- The copy and the schedule live in the `provider_snapshots` table, one row per
  provider query (key `celestrak:visual`). A restart or a second process does not
  fetch again inside the window. A lease on the row makes the fetch single across
  processes.

A request is answered from the stored copy at once. When the copy is due, one
background refresh starts. A request that finds no copy it may serve (nothing
stored, or one older than 7 days) waits up to 8 s for that refresh
(`SKY_SATELLITES_FIRST_WAIT_S`) and answers `available: false` if it is not back.

Logs carry no URL, no position and no text of an upstream exception.

| Setting | Default | Bounds |
|---|---|---|
| `SKY_SATELLITES_ENABLED` | off | exactly `1` turns it on |
| `SKY_OBJECTS_RATE_PER_MIN` | 30 per account | 6 to 600 |
| `CELESTRAK_URL` | `https://celestrak.org` | an http or https URL |

`SKY_OBJECTS_RATE_PER_MIN` is shared by the sky-object routes (satellites,
balloons and launches). Over it an account gets a 429 with `Retry-After`. A bad
value of it or of `CELESTRAK_URL` falls back to the default with a warning
that never quotes the value. The flag is `SKY_SATELLITES_ENABLED=0` in
`docker-compose.yml` and in every `deploy/env.*.example`; it is turned on through
the repo-root `.env`, as `SKY_AIRCRAFT_ENABLED` is. The other two are not passed
by compose, so a container reads them from `backend/.env`. The existing
`location /api/auth/me/sky` on the `api` zone covers the route; nginx has no
change. Launches keep their copy in `provider_snapshots` too; balloons do not,
see the next section.

### Sky balloons for the app

`POST /api/auth/me/sky/balloons` answers a signed-in app account (the account
cookie, as the aircraft route) with the weather balloons near a place. The body
is `{"lat": .., "lon": ..}`, read after the account, the flag and the rate are
checked. The place is never in a URL or a log, and never sent to SondeHub. The
answer is
`{"available", "stale", "fetched_at", "attribution", "balloons"}`. The data is
CC BY-SA 2.0, so every answer carries
`"attribution": "Radiosonde data from SondeHub, CC BY-SA 2.0"`, and the app shows
it. Each balloon is `{"serial", "type", "lat", "lon", "alt_m", "vel_v_ms",
"vel_h_ms", "heading_deg", "time"}`; `type`, `vel_v_ms`, `vel_h_ms` and
`heading_deg` can be null, and `time` is ISO 8601 UTC with a `Z`.

The list holds the sondes with a frame younger than 30 min within
`SKY_BALLOONS_RANGE_KM` of the place, nearest first, at most 50. Uploader
callsigns and positions are never stored or served.

SondeHub's rules are in
https://github.com/projecthorus/sondehub-infra/wiki/API-(Beta) and
https://github.com/projecthorus/sondehub-infra/wiki/MQTT-Websockets. The first
says: "Do not regularly poll these APIs! ... We have a Websockets MQTT feed which
is the recommended way of accessing 'live' data". The second says: "Rather than
having each client connect to SondeHub directly consider running a proxy/mirror
of the data for your users". So the server keeps one mirror of the feed in
memory and answers every account from it. Nothing is polled and nothing is
written to the database. The limits below are fixed in the code.

- The mirror subscribes to the topic `batch`, which carries every live sonde in
  the world. The websocket address comes from `GET {SONDEHUB_URL}/sondes/websocket`
  at each connect. The client id starts with `retina-server-`. The client offers
  permessage-deflate; on 2026-12-22 SondeHub's feed agreed to no extension.
- At most one feed connection per server process. It opens only when a signed-in
  account asks with the flag on, and closes 10 min after the last ask
  (`SKY_BALLOONS_IDLE_S`, 600). With nobody asking there is no traffic.
- A failed connection is retried only on a later ask, after 30 s, doubling to
  10 min (`SKY_BALLOONS_RETRY_MIN_S`, `SKY_BALLOONS_RETRY_MAX_S`). A connection
  that lived 5 min resets the wait (`SKY_BALLOONS_HEALTHY_S`, 300). An ask that
  finds nothing live held waits for the connection's first batch until 8 s after
  that connection started (`SKY_BALLOONS_FIRST_WAIT_S`); later asks answer at once.
- At most 5000 sondes are kept, the latest frame of each (`SKY_BALLOONS_MAX_SONDES`).
  A frame older than 30 min is refused or dropped (`SKY_BALLOONS_LIVE_S`); one
  dated more than 5 min ahead of the server clock is refused
  (`SKY_BALLOONS_FUTURE_S`, 300). Once no batch has arrived for 30 min, every
  frame and the batch times are dropped at the next ask or batch.

`stale` is true when the feed is not live right now: it is reconnecting, silent
for 60 s, or receiving for less than 60 s, so the list may be incomplete.
`available` is false when the flag is off, or when no batch has arrived in the
last 30 min (for example the first ask's 8 s wait ran out, or SondeHub has been
down that long). `fetched_at` is when the last batch arrived, and null whenever
`available` is false. With the flag off the answer is 200 `{available: false,
stale: false, fetched_at: null, attribution: "Radiosonde data from SondeHub, CC
BY-SA 2.0", balloons: []}`, and the route touches neither SondeHub nor the rate
limit.

Measured on 2026-12-11 at 12:39Z, one 55 s sample of `batch` near the 12Z launch
peak: 57.7 messages a second carrying 568 telemetry frames, 186 live sondes,
435 KB/s of JSON. SondeHub's feed agreed to no websocket extension on
2026-12-22, so while the mirror is open the wire carries the raw stream, about
435 KB/s near the 12Z peak. The payloads compress 10.4 times as one zlib stream,
so deflate would bring that to about 42 KB/s if SondeHub ever agreed to it. The
log line at each connect names the websocket extensions the server agreed to.
The client is a small MQTT 3.1.1 subscriber (QoS 0) over `websockets`, now a
direct dependency; `paho-mqtt` and `aiomqtt` have no permessage-deflate.

| Setting | Default | Bounds |
|---|---|---|
| `SKY_BALLOONS_ENABLED` | off | exactly `1` turns it on |
| `SKY_BALLOONS_RANGE_KM` | 300 | 50 to 600 |
| `SKY_OBJECTS_RATE_PER_MIN` | 30 per account | 6 to 600, shared with satellites |
| `SONDEHUB_URL` | `https://api.v2.sondehub.org` | an http or https URL without a query |

A bad `SONDEHUB_URL` falls back to the default with one warning. The flag is
`SKY_BALLOONS_ENABLED=0` in `docker-compose.yml` and every `deploy/env.*.example`
and is turned on through the repo-root `.env`; the other two are read from
`backend/.env`. Over the rate an account gets a 429 with `Retry-After`.

### Sky launches for the app

`GET /api/auth/me/sky/launches` answers a signed-in app account (the account
cookie, as the aircraft route) with the next rocket launches. It has no body and
carries no position. The checks run in this order: account (401), flag, the
account's rate (429 with `Retry-After`), answer. The answer is
`{"available", "stale", "fetched_at", "source": "Launch Library 2 (The Space
Devs)", "launches"}`. `fetched_at` is ISO 8601 UTC to the second, with a `Z`.
Each launch is `{"id", "name", "net", "net_precision", "window_start",
"window_end", "status", "pad_name", "pad_lat", "pad_lon", "location_name",
"rocket", "mission_orbit"}`. The times are ISO 8601 UTC with a `Z`, `status` is
Launch Library 2's abbreviation (`Go`, `TBC`), and `location_name`, `rocket` and
`mission_orbit` can be null. An orbit Launch Library 2 names `Unknown` is sent as
null. `net_precision` is Launch Library 2's name for how exact `net` is, as given
(`Minute`, `Day`, `Month`, `Year` and others), or null when it gives none; only
`Second` and `Minute` make `net` the launch time. The list holds the launches
whose `net` is from 1 h ago to 7 days ahead (`SKY_LAUNCHES_WINDOW_BEFORE_S`,
`SKY_LAUNCHES_WINDOW_AFTER_S`), sorted by `net`, then `id`.

`stale` is true when the stored copy is older than 1 h (`SKY_LAUNCHES_STALE_S`).
`available` is false when nothing is stored, when the copy is older than 24 h
(`SKY_LAUNCHES_UNAVAILABLE_S`; launch times slip, so a day-old list is not
shown), or when the flag is off. With the flag off the answer is 200
`{available: false, stale: false, fetched_at: null, source: "Launch Library 2
(The Space Devs)", launches: []}`, and the route touches neither Launch Library 2
nor the rate limit. A result missing a field the answer needs is dropped; only
the count of dropped results is logged.

Launch Library 2's rules are in
https://github.com/TheSpaceDevs/Tutorials/blob/main/faqs/faq_LL2.md, which
says: "You can make 15 requests an hour without a key." It asks for a
descriptive User-Agent, and every request names this server in it. The dev
server, `lldev.thespacedevs.com`, has no limit but serves stale data, so it is
never used in production. The server sends one query, with gzip:
`https://ll.thespacedevs.com/2.3.0/launches/upcoming/?format=json&limit=50&mode=normal&ordering=net`.

Measured on 2026-12-11 at 12:45Z, one production call: 200, 476 upcoming
launches in all, the 50 returned reach 2027-02-01, so 50 covers far more than
the 7 days kept; about 60 KB gzip on the wire.

- A fetch happens only on demand, when an app request finds the stored copy due.
  No timer runs.
- At most one fetch per 15 min, 4 an hour (`SKY_LAUNCHES_REFRESH_S`).
- After a non-200, a timeout or a network error there is no new attempt for
  15 min (`SKY_LAUNCHES_FAILED_RETRY_S`). After a 429 the wait is the later of
  its `Retry-After` and 15 min, with `Retry-After` capped at 24 h
  (`SKY_LAUNCHES_RETRY_AFTER_CAP_S`). A 200 that is not a launch list, or whose
  every result is dropped, counts as a failure and keeps the stored copy; one
  with an empty list is stored.
- The copy and the schedule live in the `provider_snapshots` table (key
  `ll2:upcoming`). A restart or a second process does not fetch again inside the
  window. A 15 min lease on the row (`SKY_LAUNCHES_LEASE_S`) makes the fetch
  single across processes; a fetch that died half way is waited out as a failure.

A request is answered from the stored copy at once. When the copy is due, one
background refresh starts. A request that finds no copy it may serve (nothing
stored, or one older than 24 h) waits up to 8 s for that refresh
(`SKY_LAUNCHES_FIRST_WAIT_S`) and answers `available: false` if it is not back.
Logs carry no URL and no text of an upstream exception.

| Setting | Default | Bounds |
|---|---|---|
| `SKY_LAUNCHES_ENABLED` | off | exactly `1` turns it on |
| `SKY_OBJECTS_RATE_PER_MIN` | 30 per account | 6 to 600, shared with satellites and balloons |
| `LAUNCH_LIBRARY_URL` | `https://ll.thespacedevs.com` | an http or https URL without a query |

A bad `LAUNCH_LIBRARY_URL` falls back to the default with one warning. The flag
is `SKY_LAUNCHES_ENABLED=0` in `docker-compose.yml` and in every
`deploy/env.*.example`, and is turned on through the repo-root `.env`.

### Sky sources for the app

`GET /api/auth/me/sky/sources` answers a signed-in app account (the account
cookie, 401 otherwise) with `{"satellites", "balloons", "launches"}`, each true
when that source's flag is on (exactly `1`) and false when it is off. It has no
body, costs no rate, and reads no database and no provider. The app reads it so
that it asks only the sources that are on, and never sends its place to the
balloons route while that route is off.

---

## 6. Aircraft JSON Builder (`build_combined_aircraft_json`)

Runs every 1 s in the `_aircraft_flush_executor` thread. Priority order
for deduplicated hex codes:

1. **Single-node geolocated tracks** (per-node LM solver) — with or without ADS-B.
2. **Multi-node solved tracks** — takes precedence over single-node for the same hex.
3. **ADS-B-only aircraft** — aircraft seen in ADS-B but not yet tracked by radar.
4. **Ground truth** (simulation only) — injected from the fleet orchestrator,
   keyed separately and not displayed as aircraft markers.
5. **Pending detection arcs** — bistatic ellipse arcs for promoted (non-TENTATIVE)
   tracks that don't have a known ADS-B position.

The result is broadcast to all WebSocket clients and written to
`tar1090_data/aircraft.json`. The broadcast fans its sends out with
`asyncio.gather`, so it costs one 5 s send timeout in total no matter how many
clients are wedged (`ws_send_timeouts` in `/api/admin/metrics` counts the
clients dropped that way).

**Stale-store GC does not run here.** `services/feed_gc.py`
(`prune_stale_stores` for `adsb_aircraft`, `known_claims`,
`ground_truth_trails`, `track_histories`, `track_arc_motion`,
`track_last_emit`/`track_gate_hold`, plus `prune_multinode_tracks` for the
lane-aware `multinode_tracks` expiry) runs on its own 5 s timer,
`services/tasks/feed_gc.py::feed_gc_task`. It used to run inside this builder,
which meant a stalled broadcast — or an idle `state.aircraft_dirty`, which
skips the build entirely — stopped GC server-wide while frame workers and
solver threads kept writing those stores. The builder still calls
`prune_multinode_tracks` (idempotent) before reading its snapshot, and then
only reads.

---

## 7. Empirical Coverage & Learned FOV

Each node accumulates an empirical picture of where it can actually see
(`retina_analytics.empirical_coverage`, 72 × 5° bearing bins, persisted on the
`coverage_data` volume). Under `FOV_MODE` (`off | shadow | active`) that
learned field-of-view replaces the theoretical beam wedge as the association
grid and solver beam gate; the theoretical beam (declared aim, or the
broadside+90° fallback for nodes that never declared one) is only a *prior*
that binds until a bin has evidence. Broadening is fast (3 ADS-B-calibrated
positives open a bin; 10 extend range to P95 × 1.25); shrinking requires
negative evidence over time (≥3 recorded disappearances spanning ≥10 min,
newer than the bin's last positive) — absence of traffic never shrinks.

**Under `KNOWN_LANE_MODE != off` the CLAIM lane is the only calibration
source.** The emit-loop path below is silenced, for a different reason per
mode. In `binding` (the default since #240, 2026-08-25) claiming strips every
detection it binds from the frame *before* the tracker sees it, so
`track.last_detection_adsb_hex` — the thing that path gates on — is only ever
set by the tagged detections claiming did **not** take: adverse selection, the
worst binds, and for a synthetic node nothing at all. Measured on the test
deployment 2026-09-13: every synthetic node's newest calibration point was
dated 2026-08-25, i.e. the path had been dead for 19 days, and the trickle real
nodes still received (newest 3–6 days old) was 5–41 % out of the node's own
declared wedge. In `shadow` nothing is stripped, so both paths would see the
same detection and record it twice.

**What counts as a calibration positive from a claim is deliberately narrow.**
`services/known_claiming.py::_calibration_from_claim` runs on every claim the
lane makes and records a point only when all five hold. They are charged in
order, so exactly one counter moves per claim and the six sum to the claim
count (`known_claims.calibration_recorded` /
`known_claims.calibration_rejected.*` in `/api/test/solver-stats`):

1. **not a follow claim, and not a hold with no live transponder behind it**
   (`calibration_claims_rejected_hold`) — a bare hold is the node's own
   prediction of its own measurement, a follow is the lane's own published
   solve, and both would feed the polygon what the polygon is used to judge.
   A **refreshed** hold is neither: see below;
2. **fresh fix at the frame instant** — `CAL_MAX_ADSB_AGE_S` (10 s), the same
   rule the emit path uses (`rejected_stale_fix`). Claiming itself tolerates
   45 s, because dead reckoning is what its age-scaled gate is for;
3. **tight residual, unscaled by fix age** — `CAL_CLAIM_DELAY_US` (3 µs) and
   `CAL_CLAIM_DOPPLER_HZ` (8 Hz) against the claim's own prediction
   (`rejected_residual`). The claim gate is 10 µs / 25 Hz, which is where it
   has to be to bind an echo at all; simulator measurement noise is σ 0.1–0.2
   µs / 2–4 Hz, so 3 µs / 8 Hz is still > 5σ at the noisy end while shrinking
   the delay × Doppler area a wrong aircraft can land in by ~10×;
4. **uncontested and exclusive** (`rejected_contested`) — no established dark
   global's projection inside the claim gate (the existing `contested` flag),
   **and** no other known hex whose predicted (delay, Doppler) for this frame
   lies inside the full age-scaled claim gate of this detection. The second
   half is why the path-2 candidate list is now built for every frame carrying
   detections and without skipping already-claimed hexes — the
   `claimed_hexes` skip moved to the assignment's column build, so claiming is
   unchanged and a path-1 tag is still judged against the rest of the cache;
5. **mature link** (`rejected_immature`) — `CAL_CLAIM_MIN_CLAIMS` (3) claims
   of this hex by this node with no gap over `CAL_CLAIM_STREAK_GAP_S` (10 s,
   frame time). The counterpart of the emit path's `n_detections >= 3`, kept
   in its own store in `known_claiming.py` rather than in the hold store,
   which `KNOWN_HOLD_MAX_GAP_S <= 0` disables entirely. Every claim rule 1
   lets through advances the streak, including ones that fail rules 3–4:
   those are still evidence of the link, just not clean samples.

The position recorded is the claim's fix **dead-reckoned to the frame
instant** — the position the assignment gated on, not the reported one — which
is why `record_claim_calibration` does not apply
`CAL_FIX_DETECTION_SKEW_S`: dead reckoning makes that skew zero by
construction.

**The refreshed hold, and why a blind node calibrates at all.** Path H runs
*before* path 2 and every claim creates a hold, so from the second frame of a
link onwards a node that sends no `frame["adsb"]` — every hardware receiver
without its own ADS-B correlation — is claiming through path H. Refusing all
of those under rule 1 left such a node at **0.12 points per node-minute**
(97 % of its claims charged to `rejected_hold`) against the ~50 a tagged node
gets, because rule 1 fired before the maturity streak was even touched, so the
link could never mature. But a hold carrying `extra["fix_refreshed"]` has
already been compared against a **live** cached fix inside path 2's own
age-scaled gate — that is the consistency rule in `_claim_holds` — and the
claim carries that fix. It is a path-2 claim in everything but which path
found the detection, so calibration judges it as one: rule 2 against the fresh
fix's `fix_ts_ms`, **rule 3 against the fresh fix's own prediction rather than
the hold's propagated one**, rule 4 against the same candidate population as
any other claim, and the recorded position is that fresh fix dead-reckoned to
the frame instant (carried on the claim's private `extra`, filtered back out
before the registry record is written, exactly like path 2's). Judging rule 3
on the hold's own prediction would be circular: a hold predicts this node's
next measurement from this node's last one, so its residual is near zero
whatever aircraft is really out there. A hold whose fix is gone or has aged
past `KNOWN_CLAIM_MAX_FIX_AGE_S` carries no `fix_refreshed` and is still
refused by rule 1.

Measured offline (`backend/scripts/calibration_attribution_bench.py`, 20
synthetic nodes, 3 seeds × 5 simulated minutes, truth read off the simulator's
per-detection hex before the tags are stripped): the greedy
`associate_detections_to_adsb` tags that fed the old path are 7.3–10.1 %
wrong-hex and 5.5–8.6 % out-of-wedge; every claim recorded ungated is
1.1–3.5 % / 0–1.3 %; the five rules give **0.0–0.3 % wrong-hex and 0.0 %
out-of-wedge at 51–68 points per node-minute**, in all three populations that
differ in kind — blind with holds on (the hardware-receiver case, 54–61),
blind with `KNOWN_HOLD_MAX_GAP_S=0` (path 2 alone, 51–61) and tagged (path 1,
58–68). Before refreshed holds counted, the first of those three yielded
0.11–0.39 points per node-minute with ~97 % of claims charged to
`rejected_hold`.

**Under `KNOWN_LANE_MODE=off` the emit-loop path is unchanged**, and its own
rules still stand. The polygon is used to judge solves and gate association,
so it must be built only from evidence independent of both, and only from
*detections*:

- the position recorded is the aircraft's **reported ADS-B fix** (≤ 10 s old,
  `services/calibration.py`) — never a solver output;
- the node's track must have associated a real detection within
  `CAL_DETECTION_FRESH_S` (5 s) and have ≥ 3 detections — a track coasting on
  ADS-B enrichment is not evidence (`track_gates.py`);
- that newest detection must itself carry the track's own ADS-B tag — a track
  that identity-swaps onto an untagged target keeps a stale hex and would
  otherwise record the departed aircraft's position;
- the fix must be taken within `CAL_FIX_DETECTION_SKEW_S` (2 s) of the
  detection it is attributed to (the exit-smear rule; staging 2026-08-10);
- published solves record **nothing** for their contributing nodes, in every
  mode: that attribution rides on the very association the polygon judges, and
  under an active FOV gate it once formed a ghost → positive → wider-gate
  feedback loop.

**A tagless node calibrates through its refreshed holds**, which is what the
refreshed-hold rule above exists for; `rejected_hold` on such a node now means
the transponder itself is gone, not that path H took the claim.

**What is published as a REAL node's detection area is evidence only.** Under
`FOV_MODE=off` — the default, and what production and test run —
`empirical_coverage.polygon` in `/api/radar/analytics` is built by
`EmpiricalCoverageState.to_polygon(evidence_only=True)`: a bin is drawn only
when its own count reaches `FOV_OPEN_MIN_POINTS`, at its own clamped P85;
holes of at most `EVIDENCE_GAP_MAX_BINS` (2 bins, 10°) inside a lobe are
bridged; every other unobserved bearing collapses to the receiver apex. There
is no theoretical clip. It used to be clipped to the node's declared
`beam_azimuth_deg`/`beam_width_deg`, which are configuration — most nodes'
aim was never surveyed — so measured bins outside the declared wedge were
zeroed (radar3, 2026-09-06: evidence in all 72 bins reaching 17–65 km,
published as a 120° pie slice). The theoretical beam is never published as a
detection area, and the map draws nothing for a node with no polygon rather
than a sector nobody measured. Under `FOV_MODE=shadow|active` the published
polygon is the learned wedge instead, which is itself evidence-derived.

**A SYNTHETIC node publishes its declared wedge instead.** The simulator emits
a detection only for an aircraft inside the node's declared cone
(`retina_simulation/world.py::_aircraft_in_detection_cone`: bearing within
`beam_azimuth_deg ± beam_width_deg/2`, range within `max_bistatic_range_km` on
the differential when declared, else within `max_range_km` on the RX
distance), so for a simulated node the cone *is* the detection area by
definition — and the evidence is the unreliable half, because the calibration
points come from ADS-B hexes bound to tracks and roughly a third of those
binds are to the wrong aircraft. Measured on test 2026-09-13,
`synth-GVL-SCAT-0032` (42° beam) held 3,037 calibration points of which 47 %
lay outside its wedge (34 % ignoring the two edge bins), 55 out-of-wedge bins
had opened, and the published polygon covered 71 of 72 bearings: a 42° beam
drawn as a disc. So `services/node_registration.py::register_node_blocking`
passes `declared_geometry_is_truth=is_synthetic_node(node_id)` to
`NodeAnalyticsManager.register_node`, and those nodes publish
`EmpiricalCoverageState.declared_wedge_polygon()` — the prior azimuth and
width at `_reach_at` on each bearing, with no clamp, no bins and no
minimum-points gate, so it is served from the moment the node registers.
Real nodes never take this path: their declared aim is unsurveyed
configuration, which is exactly what the paragraph above exists to keep off
the map. Every summary names its rule in `empirical_coverage.polygon_source`
(`declared` / `evidence` / `learned`), and the map quotes a declared beam only
when it reads `declared` (`dashboard/src/pages/map/nodeSites.ts::coverageLine`).
The fuzz rewrite is unchanged: `public_location.translate_polygon` shifts a
declared wedge rigidly like any other polygon.

**Every public node payload carries a `node_ref`.** `/api/radar/analytics`
(both variants), `/api/radar/analytics/{node_ref}` and `/api/radar/nodes` each
carry one per node, and it is always the key the entry is published under, as
`backend/services/node_refs.py` resolves it. A node that the resolver withholds is
dropped from the payload rather than carried under some other name, so the
field and the key cannot name a node differently. The map shows
only `node_ref`; the `node_id` remains the join key on the wire and in the
client.

`CALIBRATION_SCHEMA` (currently 6) versions what a stored positive *means*;
persisted state with an older schema is discarded and relearned at node
registration, on every deployment, with no operator action (the ledger of
past bumps is in `empirical_coverage.py`).
