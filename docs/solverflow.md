# Solving pipeline — visual map

This doc traces the **solving path**: detections landing on a TCP socket to
positioned aircraft on the map. It covers ingest, the frame driver, the known
lane, the dark lane, the solver gate stack, and publication.

It does **not** cover auth, HTTP routes, the dashboard, node registration/
ownership, or the simulation fleet — see [`architecture.md`](architecture.md)
for those. For per-track single-node display gates and feed assembly detail
beyond what publication needs, see [`pipeline.md`](pipeline.md) (its own §3 is
stale on the known lane and pool fallback — this doc is the current source for
those two topics).

References name a **file and a symbol**, never a line number: paths are
repo-relative to `backend/`, except the `libs/*` ones, which are already fully
qualified (those are separate submodule repos vendored under `libs/`). Line
numbers were what this document used to carry, and they were stale within two
weeks of being written — every one of them had drifted by the time anyone
followed it. A symbol survives an edit above it, so grep for the name.

## Legend

```mermaid
flowchart LR
    A["Stage / step"]
    B{"Gate — pass/fail decision"}
    C[["Queue or pool"]]
    D["Inert in production"]:::inert
    A -.->|"fail path"| D
    A -->|"pass path"| B

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

Solid arrows are the live path. Dashed arrows and the grey style mark branches
that exist in code but are switched off in production today (inline CV fit,
the bottom-up doppler gate, every mode flag except `KNOWN_LANE_MODE` and
`DARK_FOLLOW_MODE`, the latter in `shadow` — it claims, solves and records, but
publishes nothing and takes nothing away from the dark lane). Diamonds
are gates; a failed gate either drops the item or routes it to a fallback —
labeled on the arrow.

---

## 1. Overview: two lanes, one pool

```mermaid
flowchart TD
    ingest["Ingest: 4 producers"] --> fq[["frame_queue asyncio.Queue"]]
    fq --> fp["frame_processor_loop: process_one_frame"]

    fp --> known["Known lane: claiming"]
    fp --> dark["Dark lane: tracker + association"]

    known -->|"binding: strips claimed detections"| dark
    known --> knownq["known-lane solver pass<br/>(rides solver worker loop)"]

    dark --> sq[["solver_queue"]]
    knownq --> pool
    sq --> pool[["solver worker pool<br/>SOLVER_WORKERS threads + process pool"]]

    pool --> gates{"Gate stack<br/>6.1 - 6.10"}
    gates -->|"pass"| pub["Publication<br/>state.multinode_tracks"]
    gates -->|"fail"| hist[("solve history<br/>counters + rejected_*")]

    pub --> flush["aircraft_flush_task, 1 Hz"]
    flush --> map["aircraft.json + WebSocket -> map"]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

One frame_queue feeds N frame-processor workers. Each frame is split inline:
the known lane claims detections that match a live ADS-B identity, and
(only in `binding` mode) removes them before the dark lane's tracker and
association ever see them. Both lanes ultimately enqueue candidates onto the
**same** `solver_queue`, drained by the **same** worker threads — the known
lane rides the solver loop's idle cycles rather than owning workers of its
own. Everything that reaches a solve passes through one gate stack
(`_process_solver_item`) before publication.

| Constant | Value | Defined in |
|---|---|---|
| `frame_queue` size (`FRAME_QUEUE_SIZE`) | 10000 | `core/state.py` |
| `solver_queue` size (`SOLVER_QUEUE_SIZE`) | 200 | `core/state.py` |
| `FRAME_WORKERS` | 4 (compose sets 6) | `core/state.py` (`FRAME_WORKERS`), `docker-compose.yml` |
| `SOLVER_WORKERS` | 2 daemon threads + same-size process pool | `services/tasks/solver_pool.py` (`_N_SOLVER_WORKERS`, `_make_solver_pool`) |
| `KNOWN_LANE_MODE` default | `binding` | `core/state.py` (`KNOWN_LANE_MODE`) |
| `SOLVER_ALT_MODE` default | `sweep` | `core/state.py` (`SOLVER_ALT_MODE`) |
| `SOLVER_FREE_ALT_STARTS` default | 1 | `core/state.py` (`SOLVER_FREE_ALT_STARTS`) |

---

## 2. Ingest and the per-frame driver

```mermaid
flowchart TD
    subgraph producers["Four producers"]
        p1["TCP (primary)<br/>tcp_handler._enqueue_detection"]
        p3["v1 node HTTP API<br/>node_stream._file_frame"]
        p4["Legacy HTTP radar routes<br/>radar.ingest_detections(_bulk)"]
        p5["Startup priming<br/>node_pipeline.prime_pipeline"]
    end

    p1 --> gA{"Gate A: timestamp present?"}
    gA -->|"no"| dropA["dropped silently"]:::inert
    gA -->|"yes"| adsbfast["ADS-B fast path<br/>writes state.adsb_aircraft<br/>regardless of queue pressure"]
    adsbfast --> gB{"Gate B: rate limit<br/>NODE_FRAME_MIN_INTERVAL_S 1.0s/node"}
    gB -->|"too soon"| dropB["dropped"]:::inert
    gB -->|"ok"| gC{"Gate C: queue full?"}
    gC -->|"yes"| dropC["frames_dropped counter<br/>+ rate-limited warning"]:::inert
    gC -->|"no"| fq[["frame_queue"]]

    p3 --> gD{"node in<br/>state.connected_nodes?"}
    gD -->|"no"| dropD["frames_dropped + refused"]:::inert
    gD -->|"yes"| fq
    p4 --> fq
    p5 --> fq

    fq --> drain["frame_processor_loop: pop (node_id, frame),<br/>run process_one_frame in executor"]
    drain --> s22["2.2 record_detection_frame"]
    s22 --> s23["2.3 KNOWN LANE claiming (Stage 3)"]
    s23 --> s24["2.4 ADS-B seed auto-tag<br/>(ADSB_SEED_MODE=active only)"]
    s24 --> s25["2.5 tracker + single-node LM<br/>pipeline.process_frame"]
    s25 --> s26["2.6-2.7 track views + record_node_tracks"]
    s26 --> s28["2.8 node_associator.submit_tracks_round<br/>(dark-lane association)"]
    s28 --> s29["2.9 assemble solver_inputs"]
    s29 --> gE{"2.10 n_nodes >= 2?"}
    gE -->|"no"| skipE["skip"]:::inert
    gE -->|"yes"| sq[["solver_queue.put_nowait"]]
    gE -.->|"queue full"| dropE["solver_queue_drops<br/>+ alert every 100"]:::inert
    s29 --> s211["2.11 ADS-B extraction<br/>(non-TCP sources)"]
    s29 --> s212["2.12 archive buffer append"]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

The ordering inside `process_one_frame` (`services/frame_processor.py`) is
load-bearing, not incidental: claiming (2.3) runs **before** ADS-B seeding
(2.4) so a node-supplied `adsb` field is still distinguishable from a claim,
and both run **before** the tracker (2.5) so that, in `binding` mode, a
claimed detection never reaches the dark-lane tracker or association at all
— see the ordering comment at the head of `process_one_frame`'s claiming step.

**Path H (the hold).** Paths 1 and 2 re-ask every frame whether a transponder
fix explains a detection, so when the tags stop and the cached fix ages past
`KNOWN_CLAIM_MAX_FIX_AGE_S` an aircraft that has done nothing unusual falls
into the dark pool and comes back as a freshly-minted `mn-dark-*` ghost beside
itself.  A claim is evidence on its own terms — this node's echo of this hex
sat at that (delay, Doppler) — so `state.known_track_holds` keeps the last two
samples per (node, hex) and path H predicts the next frame from them, delay
propagated from the measured Doppler (`d(delay_us)/dt = -doppler_hz * 1e6 /
fc_hz`).  It runs **after path 1 and before path 2**, which is the requirement
rather than an implementation detail: a linked track must not be peelable to
another hex's dead-reckoned fix.  There is no maximum hold duration — as long
as the track keeps matching, it stays linked — but a hold may never contradict
a live transponder: with a fresh fix on file the matched detection must pass
path 2's gate for that hex too, or the hold is dropped
(`known_hold_dropped_disagree`).  Downstream, `known_lane._build_solver_input`
seeds a stale-fix solve from the lane's own last published `mn-adsb-<hex>`
solve instead of the drifting dead-reckoned fix (`seed_source: "kf"`), and
`aircraft_feed._claimed_single_node_entries` skips a singly-claimed hold whose
fix has aged out rather than drawing the aircraft at a position nothing
measured.

**Follow and re-anchor (the silent aircraft's other two failure modes).**  A
hold only helps the nodes that already had the aircraft: a node that ACQUIRES
one mid-silence has no tag, no fresh fix and no hold, so its detections start a
dark twin beside the lane's own entry.  `known_claiming._follow_states` offers
the lane's published `mn-adsb-<hex>` position (at most `KNOWN_FOLLOW_MAX_AGE_S`
old, `KNOWN_FOLLOW_MIN_SOLVES` solves behind it, velocity from the filter) to
path 2 as an ordinary candidate — same visibility gate, prescreen, age-scaled
gates and Hungarian — and the resulting claim carries the hex's ORIGINAL stale
fix plus `follow: True` (`known_follow_claims`), so the new node holds the
track from the next frame on.  And because a kf seed is a prior rather than a
measurement, a turn during the silence drifts it along the old heading until
the honest solves fall outside `_MAX_DISPLACEMENT_KM` of it and stop being
published, which freezes the prior and makes the state permanent.
`known_lane._reanchor` breaks that: `KNOWN_LANE_REANCHOR_STREAK` consecutive
kf-seeded ghosts that agree with EACH OTHER (a wrong solve is wrong somewhere
new each time) are published as label `reanchored` (`known_lane_reanchored`).
A fix-seeded ghost never re-anchors — a live transponder stays the lane's truth
gate.  Both counters ride the solver-stats `known_claims` / `known_lane`
blocks.  Related: `track_filter._adsb_velocity` now ignores a cached fix older
than `KNOWN_CLAIM_MAX_FIX_AGE_S`, so a pre-silence heading can no longer pull
the filter's velocity (and with it the dead-reckoned prior) off the turn.
Frame-level gates (A/B/C on TCP, plus the connected-node check on the v1 API)
sit ahead of everything else; nothing downstream sees a frame that failed
one of them.

| Constant | Value | Defined in |
|---|---|---|
| Gate A: timestamp required | — | `tcp_handler._enqueue_detection` |
| Gate B: `NODE_FRAME_MIN_INTERVAL_S` | 1.0 s/node, counted as `node_frames_rate_limited` | `tcp_handler` (`_NODE_MIN_INTERVAL_S`, `_enqueue_detection`) |
| Gate C: QueueFull | `frames_dropped` counter | `tcp_handler._enqueue_detection` |
| `process_one_frame` entry | — | `services/frame_processor.py` |
| Ordering rationale (claim → seed → tracker) | — | `frame_processor.process_one_frame` |
| Gate 2.10: `n_nodes < 2` skip | — | `frame_processor.process_one_frame` |

---

## 3. The known lane

```mermaid
flowchart TD
    entry{"Entry gate:<br/>KNOWN_LANE_MODE != off<br/>AND frame delay truthy"}
    entry -->|"no"| dark0["untouched -> dark lane"]:::inert
    entry -->|"yes, but exception"| failopen["known_claims_errors<br/>FAIL OPEN to dark lane"]:::inert
    entry -->|"yes"| path1["Path 1: node-tagged<br/>frame['adsb'] index-aligned"]
    entry --> pathH["Path H: Hungarian over<br/>this node's HELD tracks<br/>(state.known_track_holds)"]
    entry --> path2["Path 2: Hungarian over<br/>cached ADS-B (state._adsb_for_seeding:<br/>node-sent, over adsb-service fallback)"]

    path1 --> gP1{"dict, normalizable hex,<br/>hex unclaimed, finite lat/lon"}
    gP1 -->|"no"| skip1["skipped"]:::inert
    gP1 -->|"yes"| claim1["claim recorded<br/>(no residual re-gate)"]

    path2 --> gFresh{"age_s <= KNOWN_CLAIM_MAX_FIX_AGE_S 45.0s"}
    gFresh -->|"no"| skip2["excluded"]:::inert
    gFresh --> gScreen{"range prescreen: equirect sq-dist<br/>on REPORTED position vs<br/>effective_radius x 1.02 + v_max*age"}
    gScreen -->|"outside"| visrej["known_claims_visibility_rejects"]:::inert
    gScreen -->|"inside"| drpos["dead-reckon position<br/>to frame epoch"]
    drpos --> gVis{"geometric visibility gate<br/>_point_in_beam on DR position"}
    gVis -->|"not visible"| visrej
    gVis -->|"visible"| pred["predict_observation<br/>(expected delay/Doppler)"]
    pred --> gGate{"age-scaled cost gate<br/>d_gate=10.0us, f_gate=25.0Hz,<br/>scaled by 1+min(age,45)/45"}
    gGate -->|"infeasible"| infeasible["cost = 1.0e6, excluded<br/>by linear_sum_assignment"]:::inert
    gGate -->|"feasible"| claim2["claim recorded<br/>(REPORTED ADS-B position,<br/>not the DR position)"]

    pathH --> gGap{"frame-time gap<br/><= KNOWN_HOLD_MAX_GAP_S 8s"}
    gGap -->|"no"| expired["entry dropped,<br/>known_hold_expired"]:::inert
    gGap -->|"yes"| predH["predict from the node's OWN<br/>last claim: delay += -doppler*1e6/fc * dt,<br/>doppler += clipped rate * dt"]
    predH --> gGateH{"gate = 1.5us + 1.0us/s * dt,<br/>20Hz + 10Hz/s * dt"}
    gGateH -->|"infeasible"| infeasible
    gGateH -->|"feasible"| gAgree{"fresh cached fix for this hex?<br/>must ALSO pass path 2's gate"}
    gAgree -->|"disagrees"| dropH["hold dropped,<br/>known_hold_dropped_disagree;<br/>hex falls through to path 2"]:::inert
    gAgree -->|"agrees, or fix stale/absent"| claimH["claim recorded, hold=True,<br/>hold_gap_s, STORED fix<br/>(original fix_ts_ms)"]

    claimH --> contest
    claim1 --> contest{"Contention check<br/>vs claim_eligible dark tracks<br/>(n_nodes>=3 OR solve_count>=2)"}
    claim2 --> contest
    contest -->|"residual within gate"| contested["flagged + counted,<br/>dark track kept"]
    contest -->|"outside gate"| clean["clean claim"]
    contested --> out["state.known_claims[hex] deque<br/>+ node-trust residual"]
    clean --> out

    out --> mode{"KNOWN_LANE_MODE"}
    mode -->|"off"| m0["claiming never runs"]:::inert
    mode -->|"shadow"| m1["frame untouched;<br/>solver pass runs,<br/>never publishes"]
    mode -->|"binding"| m2["strip_claimed_detections<br/>from frame -> dark lane;<br/>solver pass publishes truth_match<br/>as mn-adsb-hex"]

    m1 --> solve["known-lane solver pass<br/>(3c)"]
    m2 --> solve
```

The range prescreen is an optimization with no semantics of its own: its
radius (`effective_radius_km × _SCREEN_MARGIN` plus `_V_MAX_MS × |age|` of
possible aircraft motion, east-west scaled at the poleward edge of the screen,
longitude delta wrapped at the antimeridian) is provably weaker than every
branch of `_point_in_beam`, so it can only reject candidates the gate would
also reject — a differential property test in `test_known_claiming.py`
(`TestRangePrescreen`) holds the two paths verdict-identical. A prescreen
failure increments the same `known_claims_visibility_rejects` counter as a
gate failure: same event, same meaning, just caught cheaper.

**Mode semantics** (`KNOWN_LANE_MODE`, read once in `core/state.py`,
default `binding`; an unrecognized value falls back to `shadow`, not to the
default — a typo should degrade to the inert mode, not the acting one):

| Mode | Claiming | Frame the dark lane sees | Known-lane solver | Publication |
|---|---|---|---|---|
| `off` | never runs | untouched | returns 0 immediately (`known_lane.run_known_lane_pass`); worker never even calls it (`solver._run_solver_worker`) | none |
| `shadow` | runs, records claims + residuals + counters | untouched | runs: solves, classifies, records accuracy samples | never |
| `binding` | runs | `strip_claimed_detections` removes claimed indices (called from `frame_processor.process_one_frame`) | runs | `truth_match` results whose geometry passes `KNOWN_PUBLISH_MAX_DELAY_DOP_KM_PER_US` and whose `rms_delay` passes `KNOWN_PUBLISH_MAX_RMS_DELAY_US` publish into `state.multinode_tracks` as `mn-adsb-<hex>`; ghosts never publish |

`strip_claimed_detections` (`services/known_claiming.py`) returns a copy
with claimed indices removed from `delay`/`doppler`/`snr`/`adsb`; the
original frame still feeds the archive and ADS-B extraction (steps 2.11-2.12)
unchanged.

### 3c. Known-lane solver pass

```mermaid
flowchart TD
    arm["Solver worker loop arms known_lane<br/>at thread start (solver._run_solver_worker)"]
    arm --> drain["After every queue-drain iteration,<br/>call maybe_run_pass"]
    drain --> gm{"mode == off?"}
    gm -->|"yes"| ret1["return"]:::inert
    gm -->|"no"| gl{"_PASS_LOCK<br/>non-blocking acquire"}
    gl -->|"held by other worker"| ret2["skip this cycle"]:::inert
    gl -->|"acquired"| gi{"now - last_pass_ts<br/>< _PASS_MIN_INTERVAL_S 2.0s?"}
    gi -->|"yes"| ret3["return"]:::inert
    gi -->|"no"| pass["run_known_lane_pass:<br/>for each hex in state.known_claims"]

    pass --> sel["_select_claims: newest usable<br/>claim PER NODE"]
    sel --> gstale{"stale?<br/>now - ts > _CLAIM_MAX_AGE_S 45.0s"}
    gstale -->|"yes"| dropstale["dropped"]:::inert
    gstale -->|"no"| gcontest{"contested?"}
    gcontest -->|"yes"| dropcontest["dropped"]:::inert
    gcontest -->|"no"| gnodes{">= 2 distinct nodes?"}
    gnodes -->|"no"| dropn["skip hex"]:::inert
    gnodes -->|"yes"| gspread{"nodes trailing newest by<br/>> _CLAIM_SPREAD_S 5.0s?"}
    gspread -->|"trimmed below 2"| dropspread["skip hex"]:::inert
    gspread -->|"ok"| gdedup{"_last_attempt_ts_ms[hex]<br/>>= newest_ts?"}
    gdedup -->|"yes, no newer claim"| skipdedup["skip: dedup on newest claim"]:::inert
    gdedup -->|"no"| build["_build_solver_input:<br/>DR ADS-B fix as guess,<br/>alt_km PINNED from alt_baro,<br/>known_lane: True"]

    build --> stamp["_last_attempt_ts_ms<br/>stamped BEFORE solve"]
    stamp --> attempt["_attempt: single solve<br/>at pinned altitude, NO alt sweep"]
    attempt --> gconv{"converged?"}
    gconv -->|"no"| noconv["known_lane_no_converge<br/>history known_no_converge"]:::inert
    gconv -->|"yes"| errcalc["err_km = haversine(guess, raw solve)"]
    errcalc --> glabel{"err_km <= _MAX_DISPLACEMENT_KM 2.0km?"}
    glabel -->|"yes"| tm["label = truth_match<br/>history known_truth_match"]
    glabel -->|"no"| gh["label = ghost<br/>history known_ghost"]
    tm --> gpub{"mode == binding<br/>AND label == truth_match?"}
    gh --> gpub
    gpub -->|"yes"| ggeo{"delay DOP at the fix <=<br/>KNOWN_PUBLISH_MAX_DELAY_DOP_KM_PER_US 3.0 km/us?<br/>(unknown geometry passes)"}
    ggeo -->|"no"| weak["known_lane_publish_weak_geometry<br/>publish_gate='weak_geometry'<br/>accuracy sample STILL recorded"]:::inert
    ggeo -->|"yes"| grms{"rms_delay <=<br/>KNOWN_PUBLISH_MAX_RMS_DELAY_US 3.0us?<br/>(missing/None passes; n=2 usually carries 0.0)"}
    grms -->|"no"| gated["known_lane_publish_rms_rejected<br/>publish_gate='rms_delay'<br/>accuracy sample STILL recorded"]:::inert
    grms -->|"yes"| publish["_publish: multinode_key_decision<br/>-> mn-adsb-hex, smooth_solve,<br/>supersession, solve_count+=1"]
    gpub -->|"no"| noop["accuracy sample only,<br/>no feed entry"]:::inert
```

Both gates are on the PUBLISH alone: label, accuracy sample and history
outcome are identical whether they pass or not, so the free-solve measurement
below keeps measuring the solves they withhold.

The geometry gate asks whether the claim set's delay loci cross sharply enough
at the aircraft to place it. Each node's delay puts the aircraft on a curve
whose normal is the sum of the unit vectors from its transmitter and from its
receiver; `services/solve_geometry.py` turns the spread of those normals into
a dilution of precision, km of horizontal error per microsecond of delay
error, evaluated at the transponder's position. It is not a property of the
receivers. Two on one roof share the receiver term, so their curves cross at
half the angle their transmitters subtend at the aircraft: a good pair when
the towers sit either side of it, none when they share a tower farm, and the
same holds for three or four on that roof. Receivers far apart fail it too
when the aircraft is distant enough that every focus lies one way. On test
(2026-10-02) the one real n=2 pair, co-sited with towers 18 km apart, was 3%
ghosts under 2 km/µs, 8% from 2 to 3, 33% from 3 to 4 and 61% over 8. The
gate replaced a rule that withheld every solve whose receivers shared a site,
which threw away that pair's good solves and passed separated receivers'
bad ones.

The residual gate exists because a
truth_match displacement was this lane's only publish check — on test and
staging (2026-09-10/11) the tail of `mn-adsb-a85f17` (N6389R, a PA-28) put
solves with `rms_delay` 9.9-11.2 µs and a formal `pos_sigma_km` of 1.9e7 on
the map.

The module docstring of `services/tasks/known_lane.py` calls this the "free
solve invariant": the ADS-B fix seeds the initial guess and pins altitude,
nothing else — no regularization pulls the solve toward the truth position,
so the residual (`err_km`) is a genuine measurement of radar accuracy, not a
circular check. One more intentional-by-omission detail: known-lane
measurements carry `snr = 0.0` (claim records have no `snr` key), which the
LM's SNR weighting maps to a uniform weight of 1.0.

| Constant | Value | Defined in |
|---|---|---|
| `KNOWN_CLAIM_MAX_FIX_AGE_S` | 45.0 s | `known_claiming.py` (= `association.ADSB_SEED_MAX_DR_AGE_S`) |
| Path 2 gates: `KNOWN_CLAIM_DELAY_GATE_US` / `KNOWN_CLAIM_DOPPLER_GATE_HZ` | 10.0 us / 25.0 Hz, age-scaled | `known_claiming.py` (= `association.ADSB_SEED_DELAY_GATE_US` / `_DOPPLER_GATE_HZ`) |
| Prescreen slack `_SCREEN_MARGIN` | 1.02 | `known_claiming.py` |
| Prescreen speed bound `_V_MAX_MS` | 340.0 m/s | `association.py` |
| `CLAIM_MAX_GLOBAL_TRACKS` (contention reference cap, newest-first) | 200 | `association.py`, applied in `known_claiming._dark_global_projections` |
| Contention gates: `CLAIM_DELAY_GATE_US` / `CLAIM_DOPPLER_GATE_HZ` | 10.0 us / 25.0 Hz | `libs/retina-analytics/.../association.py` |
| `CLAIM_MAX_DR_AGE_S` (contention DR window) | 30.0 s | `association.py` |
| `CLAIM_ELIGIBLE_MIN_N_NODES` / `MIN_SOLVE_COUNT` | 3 / 2 | `association.py` |
| `KNOWN_CLAIMS_PER_HEX_MAX` | 64 | `core/state.py` |
| `KNOWN_HOLD_MAX_GAP_S` (path H window; **0 = feature off**, live-settable via `PUT /api/test/known-hold`) | 8.0 s of frame time | `known_claiming.py` |
| Path H gates: `KNOWN_HOLD_DELAY_GATE_US` + `KNOWN_HOLD_DELAY_RATE_US_PER_S` * dt / `KNOWN_HOLD_DOPPLER_GATE_HZ` + `KNOWN_HOLD_DOPPLER_RATE_HZ_PER_S` * dt | 1.5 us + 1.0 us/s / 20 Hz + 10 Hz/s | `known_claiming.py` |
| `KNOWN_HOLD_MAX_DOPPLER_RATE_HZ_S` / `KNOWN_HOLD_RATE_MAX_SPAN_S` | 15 Hz/s / 5.0 s | `known_claiming.py` |
| `KNOWN_FOLLOW_MAX_AGE_S` / `KNOWN_FOLLOW_MIN_SOLVES` (follow candidates; **0 = off**) | 20.0 s / 3 | `known_claiming.py` |
| `KNOWN_LANE_REANCHOR_STREAK` (**0 = off**) | 2 | `services/tasks/known_lane.py` |
| `KNOWN_PUBLISH_MAX_RMS_DELAY_US` (publish gate only) | 3.0 µs (= `SOLVER_RMS_DELAY_MAX_US`) | `services/tasks/known_lane.py` |
| `KNOWN_PUBLISH_MAX_DELAY_DOP_KM_PER_US` (publish gate only; **0 = off**) | 3.0 km/µs | `services/tasks/known_lane.py` |
| `_PASS_MIN_INTERVAL_S` | 2.0 s | `services/tasks/known_lane.py` |
| `_CLAIM_MAX_AGE_S` / `_CLAIM_SPREAD_S` | 45.0 s / 5.0 s | `known_lane.py` |
| `_ATTEMPT_TTL_S` | 600 s | `known_lane.py` |
| `_MAX_DISPLACEMENT_KM` (truth_match cutoff) | 2.0 km | `services/tasks/displacement_caps.py` |

### 3d. Dark track following (`DARK_FOLLOW_MODE`)

The same inversion, applied to aircraft that have **no transponder**. Where the
known lane claims detections against a dead-reckoned ADS-B fix, this lane
claims them against an established `mn-dark-*` track's Kalman state — the only
identity a dark aircraft has. It exists for two measured problems in the
bottom-up dark lane (§4):

- **Continuity.** Consecutive solves of one aircraft less than 5 s apart land
  on a different key 15% of the time, any gap in solving re-mints the key from
  scratch, and neighbours 3 km apart can share one. The key is chosen *after*
  the solve, by proximity (`multinode_key_decision`), so it is a guess.
- **The initial guess.** Nothing tells the solver where the aircraft is
  expected to be; a dark input starts from a quantised 3 km grid centroid.

Following fixes both at once, because the pseudo-state that predicts the
observation is also the key: the follow input carries `anchor_key` = the
followed key, and `multinode_key_decision`'s anchor branch keys the solve back
onto the same track. Continuity is then *by construction* rather than by the
proximity scan happening to pick the right neighbour.

Node-track ids were the obvious cheaper mechanism and are not safe: attaching
each solve to the newest key sharing a `source_track_ids` entry linked the
**wrong aircraft 12%** of the time in a dense metro cluster — the same reason
`_supersession_match` (§6) stopped trusting a bare shared id.

Node track ids do earn a place *inside* the gate, and only there — the
`"tracks"` verdict. Each `mn-dark-*` entry remembers the tracker track ids its
recent solves were built from (`recent_track_ids`, pruned to
`TRACK_LINK_AGE_S` = 40 s, because an id lives a median 7 s in solve records),
and a solve sharing them with a candidate the proximity gate already admits is
84-94% the same aircraft (measured 2026-09-07: 1 shared id 0.71-1.00 by
distance band, >=2 shared 0.60-1.00, both against 0.24-0.67 for none). Past the
gate the same evidence is 0.15-0.42 precise — that is the 12% mislink above,
seen from the other side — so shared ids **never widen the gate**; they only
re-rank inside it, with the candidate score becoming `d/gate` divided by
`1 + min(shared, 3)`. The one place they change a verdict rather than an
ordering is key ownership: a key the follow lane owns is joined outright on
`TRACK_LINK_MIN_SHARED_JOIN` (2) shared ids inside the gate, and on exactly one
shared id the solve is refused as a duplicate ("shadowed") even beyond
`DARK_FOLLOW_SHADOW_KM`, rather than minting the second key for an aircraft
that already has one — the dominant measured duplicate mechanism, 15 of 35
mints with a same-aircraft predecessor within 40 s.

```mermaid
flowchart TD
    build["dark_follow.follow_targets()<br/>rebuilt at most 1/s, TTL-cached"]
    build --> gkey{"key starts mn-dark-?"}
    gkey -->|"no"| skip0["ADS-B tracks are never followed"]:::inert
    gkey --> gcool{"in cooldown?"}
    gcool -->|"yes"| skip1["dropped key, waiting out<br/>DARK_FOLLOW_COOLDOWN_S"]:::inert
    gcool --> gelig{"age <= MAX_AGE_S 20s<br/>AND solve_count >= 3<br/>AND n_nodes >= 3"}
    gelig -->|"no"| skip2["not established enough"]:::inert
    gelig --> gkf{"track_filter.learned_velocity<br/>has state?"}
    gkf -->|"no"| skip3["nothing to dead-reckon with"]:::inert
    gkf --> gsig{"vel sigma <= 60 m/s?"}
    gsig -->|"no"| drop["drop_target + cooldown<br/>dark_follow_dropped"]:::inert
    gsig -->|"yes"| target["pseudo-state:<br/>lat/lon/alt, KF velocity,<br/>pos+vel sigma, world"]

    target --> claim["known_claiming path 3,<br/>per frame per node"]
    claim --> gfree{"detections left by<br/>ADS-B paths 1+2?"}
    gfree -->|"none"| skip4["ADS-B always wins"]:::inert
    gfree --> gworld{"same world as the node?"}
    gworld --> gvis{"_point_in_beam on the<br/>dead-reckoned position"}
    gvis --> gate{"Hungarian one-to-one under<br/>widened gates (below)"}
    gate -->|"infeasible"| skip5["stays in the dark pool"]:::inert
    gate -->|"claimed"| rec["state.known_claims[mn-dark-key]<br/>dark_follow: True, follow_fix<br/>dark_follow_claims"]

    rec --> mode{"DARK_FOLLOW_MODE"}
    mode -->|"off"| m0["no targets built at all"]:::inert
    mode -->|"shadow"| m1["frame untouched;<br/>pass solves + records<br/>outcome dark_follow_shadow"]
    mode -->|"binding"| m2["strip_claimed_detections;<br/>input onto solver_queue"]

    m2 --> gates["normal dark gate stack (§5)<br/>anchor_dr keying, KF smoothing,<br/>published under the SAME key"]
    m1 --> guard{"solve rejected?"}
    gates --> guard
    guard -->|"2 in a row"| drop
    guard -->|"published"| streakclear["streak cleared"]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

**The widened gates** (`dark_follow.follow_gates`). A dark pseudo-state carries
its own uncertainty, where an ADS-B fix is treated as truth, so the claim gate
is the known lane's gate **plus** that uncertainty projected into observation
space:

```
d_gate_us = 10.0 * _gate_scale(dt) + 2 * (pos_sigma_m + vel_sigma_ms * dt) / c_m_per_us
f_gate_hz = 25.0 * _gate_scale(dt) + 2 * vel_sigma_ms * fc_hz / c_m_per_s
```

A position error of `s` metres moves the bistatic range by at most `2s` (the
target can be displaced toward both transmitter and receiver); a velocity error
of `u` m/s moves the bistatic Doppler by at most `2u/λ`. Both are worst-case
projections — the true geometry factor is a cosine ≤ 1 — which is the safe
direction for a gate. Both are capped (40 µs / 100 Hz, 4× the base gates): past
there the prediction is not constraining anything and the aircraft should be
re-found bottom-up.

**The ghost lock-in guard** is load-bearing, not tidiness. Following is a
positive feedback loop — the solve keeps the key alive, the key keeps claiming
detections, and in binding mode those detections never reach the lane that
would disagree. A followed key is therefore dropped for
`DARK_FOLLOW_COOLDOWN_S` on **two consecutive rejected follow-solves** or a
velocity sigma past the ceiling, and the bottom-up lane has to re-find it.
Every follow-solve outcome reaches the guard through one hook in
`solve_history._record_solve_history` (published, every `rejected_*`,
unconverged, and the shadow pass's own record).

**...except in a turn, where the ceiling used to fire on the wrong thing.** The
display filter inflates its process noise *deliberately* when an aircraft
manoeuvres (`track_filter._entry_sigma_a`, sigma_a 1.5 → 800), so the velocity
sigma the ceiling reads is the filter loosening its grip, not losing the track —
and the drop landed hardest on the aircraft the lane most needs to follow.
Measured in the 2026-09-13 soak: **82%** of followed keys went silent for more
than 8 s inside a hard turn against 32% in straight flight, `dropped` ran 13-24
and `ineligible.vel_sigma` 12-18 per 20 min, ownership (`DARK_FOLLOW_OWN_S`)
lapsed, and the bottom-up lane minted a second key for **52%** of shown turns —
9 of 13 of those re-keys leaving a ghost behind.

So a key whose `track_filter.manoeuvre_level` is at least
`DARK_FOLLOW_MANOEUVRE_KEEP` is **kept** rather than dropped (counter
`dark_follow_kept_manoeuvre`), bounded three ways: a hard sigma ceiling
`DARK_FOLLOW_MANOEUVRE_MAX_VEL_SIGMA_MS`, a per-episode budget of
`DARK_FOLLOW_MANOEUVRE_KEEP_MAX_S` (one cooldown; the clock starts on the first
reprieved rebuild and only a return to normal flight refunds it, so a key
cannot renew it by being dropped and re-admitted), and the two-consecutive-
rejects drop, which stays fully armed.

**The gates do not widen with it.** Eligibility and gate width are two
different questions about the same sigma: `follow_gates` clamps the velocity
sigma it derives both terms from to `DARK_FOLLOW_GATE_VEL_SIGMA_CAP_MS` (115 —
the eligibility ceiling), counting `dark_follow_gate_sigma_clamped`. Without
that clamp a 300-800 m/s sigma slams the delay and Doppler gates to their
`_MAX_*` caps and the key binds whatever detection is nearby, which is the
wrong-hex binding the 115 ceiling was protecting against in the first place. A
reprieved key therefore keeps its identity through the turn while claiming at
exactly the width it claimed at before.

**Anchor dead-reckoning.** The anchor branch's flat 6 km check compares the
solve against where the entry was last *stored*. For a follow input that is
wrong by construction — its guess IS a prediction of where the anchor drifted
to — and the numbers bite: the dark displacement cap is 6.0 km and the flat
anchor gate is 6.0 km, so a solve at the edge of the gate that let it through
is at the edge of the gate that must key it, before any drift is added; at the
lane's 20 s staleness limit a 270 m/s target adds 5.4 km more. Follow inputs
therefore pass `anchor_dr=True`, which dead-reckons the anchor and applies the
proximity scan's own age-scaled gate. Every other anchored input is unchanged.

**Key ownership.** Following an aircraft is not enough on its own — the
bottom-up lane keeps solving the same sky, and its solves are still keyed by
proximity onto whatever entry is nearest. Measured on test with the lane
binding (20 min, 625 six-plus-node dark samples, `DARK_FOLLOW_MODE=binding`):

| | |
|---|---|
| follow solves published | 224, **all** anchor-keyed |
| follow-solve position error | median 0.24 km, p90 1.35 km |
| dark aircraft with 6+ nodes in cone shown on the map | **89%** (76% before the lane) |
| bottom-up solves keyed by proximity onto an existing key | 425 |
| ...that landed on a key owned by a **different** aircraft | 90 (**21%**) |
| ...onto a key the follow lane had published on within 6 s | 12 |

A cross-keyed solve moves the entry 5+ km, corrupts the KF velocity it feeds,
and can supersede the right key. A tighter spatial gate cannot separate the two
populations: same-aircraft re-key distances are p50 1.5 km / p90 4.3 km (mostly
n=2 bottom-up solves whose own position error is ~2.4 km median), which overlaps
the wrong-aircraft distances entirely. What *can* separate them is that the
follow lane already supplies every solve an established track needs — so a
bottom-up solve arriving at a freshly-followed key is either a duplicate of that
aircraft (harmful: it competes with the anchored solve and drags the filter) or
a different one (harmful: it steals the key). Neither should join.

So in **binding mode only**, `multinode_key_decision`'s proximity scan gives the
follow lane ownership of the keys it follows:

- a key the lane published on within `DARK_FOLLOW_OWN_S` (6 s, three follow-solve
  intervals) is **not a join candidate** for a bottom-up (non-anchored,
  non-ADS-B) solve;
- if the nearest such key is within `DARK_FOLLOW_SHADOW_KM` (2.0 km) of the
  solve — same dead-reckoning and same distance as `key_dist_km` — the solve is
  refused outright: `how == "shadowed"`, history outcome `shadowed_by_follow`
  carrying `follow_key` and the distance, counter `dark_bottomup_shadowed`, no
  publish, no KF update, no entry written;
- farther away it falls through to the non-followed candidates and, failing
  those, mints a key of its own as before.

The anchor and ADS-B branches are untouched, which is what keeps the follow
lane's own solves landing on their key (they are anchored, and the anchor branch
returns before the scan). The `n>=3` case rule 2 also covers implicitly: an n=2
bottom-up solve can no longer join a recently-followed key whose last published
solve had `n>=3`. `shadow` and `off` modes never consult ownership at all, so
the keying rule is byte-identical to before there.

| Constant | Value | File |
|---|---|---|
| `DARK_FOLLOW_MODE` | `shadow` (env) | `core/state.py` |
| `DARK_FOLLOW_OWN_S` | 6.0 s (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_SHADOW_KM` | 2.0 km (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_MAX_AGE_S` | 20 s (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_MIN_SOLVES` / `DARK_FOLLOW_MIN_NODES` | 3 / 3 | `services/dark_follow.py` |
| `DARK_FOLLOW_MAX_VEL_SIGMA_MS` | 115 m/s (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_INTERVAL_S` | 2.0 s (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_COOLDOWN_S` | 30 s (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_MANOEUVRE_KEEP` | 0.3 (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_MANOEUVRE_MAX_VEL_SIGMA_MS` | 600 m/s (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_MANOEUVRE_KEEP_MAX_S` | 30 s (env) | `services/dark_follow.py` |
| `DARK_FOLLOW_GATE_VEL_SIGMA_CAP_MS` | 115 m/s (env) | `services/dark_follow.py` |
| `_MAX_CONSECUTIVE_REJECTS` | 2 | `services/dark_follow.py` |
| `_TARGETS_TTL_S` (pseudo-state cache) | 1.0 s | `services/dark_follow.py` |
| Gate caps `_MAX_DELAY_GATE_US` / `_MAX_DOPPLER_GATE_HZ` | 40 µs / 100 Hz | `services/dark_follow.py` |

Observability: `/api/test/solver-stats` `counters` carries the funnel
`dark_follow_targets` (a live gauge) → `dark_follow_claims` →
`dark_follow_inputs` → `dark_follow_published`, plus `dark_follow_dropped` and
`dark_bottomup_shadowed` (the ownership refusals above). The `dark_follow`
block beside it adds `kept_manoeuvre` — the over-ceiling key-seconds the
manoeuvre reprieve covered, i.e. the subtraction from `ineligible.vel_sigma`
and from `dropped` — and `gate_sigma_clamped`, in events, one per gate pair
computed at `DARK_FOLLOW_GATE_VEL_SIGMA_CAP_MS` instead of the filter's
inflated sigma. Read them together: `kept_manoeuvre` rising while
`gate_sigma_clamped` stays at zero would mean the kept keys are claiming at
gates nothing narrowed. Records are classified
`lane: "dark_follow"` in `lane_split` and kept out of the bottom-up dark funnel,
and each carries `guess_source: "prediction"` and `follow_key`. A shadowed
record stays in the **bottom-up** funnel — it is a bottom-up solve — and shows
up as `rejects.by_reason["shadowed_by_follow"]`, with `follow_key` naming the
track that refused it.

---

## 4. The dark lane

```mermaid
flowchart TD
    frame["PassiveRadarPipeline.process_frame<br/>pipeline/passive_radar.py"]
    frame --> tracker["retina_tracker<br/>Kalman + GNN"]
    tracker --> geo["_run_geolocation per track<br/>with new data"]

    geo --> gGeoRate{"rate limit<br/>GEO_INTERVAL_S 10.0s/track"}
    gGeoRate -->|"too soon"| skipGeo["skip"]:::inert
    gGeoRate -->|"ok"| gMinDet{"min detections >= 3?"}
    gMinDet -->|"no"| skipMinDet["skip"]:::inert
    gMinDet -->|"yes"| inject["fresh ADS-B (age<60s)<br/>injected as detection[0].adsb"]
    inject --> guess{"temporal_continuity?"}
    guess -->|"yes"| warm["warm start:<br/>previous solution,<br/>max_nfev 10"]
    guess -->|"no"| cold["select_initial_guess,<br/>max_nfev 20"]
    warm --> singleLM["solve_track (single-node LM)"]
    cold --> singleLM
    singleLM --> gSuccess{"success?"}
    gSuccess -->|"no + adsb_hex"| fallback["fall back to<br/>ADS-B position"]
    gSuccess -->|"no, no hex"| none1["None"]:::inert
    gSuccess -->|"yes"| solved["ENU->LLA,<br/>classify (drone if<br/>speed<=60m/s, alt<=600m)"]
    solved --> reg["registered in<br/>state.active_geo_aircraft"]

    tracker --> views["confirmed_track_views"]
    views --> gTent{"TENTATIVE?"}
    gTent -->|"excluded"| exTent["excluded"]:::inert
    gTent -->|"COASTING/ACTIVE kept"| gHist{"len(history) >= 2?"}
    gHist -->|"no"| exHist["excluded"]:::inert
    gHist -->|"yes"| gHex{"adsb_hex: 1 distinct hex,<br/>agrees w/ track.adsb_hex,<br/>>=1 of newest 3 tagged"}
    gHex -->|"no"| hexNone["hex -> None,<br/>fails dark association"]:::inert
    gHex -->|"yes"| viewsOut["track view -> association round"]

    viewsOut --> assoc["submit_tracks_round"]
    assoc --> s1["1. store node's views<br/>(unconditional)"]
    s1 --> gEmpty{"empty tracks<br/>or no neighbours?"}
    gEmpty -->|"yes"| emptyRound["empty round"]:::inert
    gEmpty -->|"no"| gRate{"per-node rate limit<br/>ASSOC_MIN_INTERVAL_S 30.0s"}
    gRate -->|"too soon"| skipRate["skip"]:::inert
    gRate -->|"ok"| cap["neighbour cap 50/round,<br/>rotating cursor"]
    cap --> seedround["ADS-B seed round<br/>(ADSB_SEED_MODE)<br/>shadow -> forced empty after count"]
    seedround --> claimround["Top-down claim round<br/>(ASSOC_CLAIM_MODE)<br/>shadow -> forced inert after count"]
    claimround --> perNeighbour["per neighbour:<br/>overlap zone required,<br/>claimed/ADS-B-tagged tracklets<br/>excluded round-locally"]
    perNeighbour --> pair["_pair_tracks<br/>(bottom-up)"]

    pair --> coarse{"coarse delay-grid gate<br/>_batch_grid_match,<br/>delay_gate_us 5.0"}
    coarse -->|"no common grid point<br/>in both beams"| coarseFail["no pairing"]:::inert
    coarse -->|"yes"| trunc["ordered by coarse residual,<br/>truncated to pair budget<br/>(fits 8, pairs 64 per round)"]
    trunc --> velseed["Doppler velocity seed,<br/>|v| <= 340 m/s<br/>(SEED ONLY, never rejection)"]
    velseed --> merge["epochs merged"]
    merge --> cvfit["Inline CV fit:<br/>DISABLED in production<br/>cv_fit=None"]:::inert
    cvfit --> stage2["Stage-2 hypothesis selection:<br/>greedy chi2, with cv_fit=None<br/>everything lands in 'held'"]
    stage2 --> cluster["format_track_pairs_for_solver:<br/>union-find, MERGE_DIST_KM 6.0,<br/>highest-SNR per node,<br/>chi2_per_dof = worst in cluster"]
    cluster --> sq[["solver_queue"]]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

`compute_overlap_zone` (`libs/retina-analytics/.../association.py`)
underlies both the confirmed-track association round and the overlap-grid
cache: it fast-prunes non-overlapping node pairs by receiver separation,
grids the shared coverage at `ASSOC_GRID_STEP_KM` on six altitude layers that
must match the solver's `_SOLVER_ALT_LAYERS_KM`, and requires each grid
column to fall in **both** beams (`_point_in_beam`, FOV-aware only when
`FOV_MODE=active`).

| Constant | Value | Defined in |
|---|---|---|
| `GEO_INTERVAL_S` (single-node geo rate limit) | 10.0 s | `config/constants.py` (applied as `_GEO_INTERVAL_S` in `_run_geolocation`) |
| Single-node min detections | 3 | `pipeline/passive_radar.py` (`_geolocate_track_event`, `min_det`) |
| `N2_TRACK_HISTORY_MAX` (track view window) | 20 | `config/constants.py` |
| `ADSB_VIEW_TAG_FRESH_N` | 3 | `frame_processor.py` |
| `ASSOC_MIN_INTERVAL_S` | 30.0 s | `config/constants.py` |
| `ASSOC_MAX_NEIGHBORS` | 50/round | `config/constants.py` |
| `ASSOC_MAX_PAIRS_PER_ROUND` / `_MAX_FITS_PER_ROUND` | 64 / 8 | `config/constants.py`, `association.py` |
| `delay_gate_us` (bottom-up coarse gate) | 5.0 us | `association.compute_overlap_zone` (default arg) |
| `doppler_gate_hz` (bottom-up) | 30.0 Hz, **inert** — delay-only grid gate | `association.compute_overlap_zone` (default arg) |
| velocity seed cap `_V_MAX_MS` | 340 m/s | `association.py` |
| `N2_CONFIRM_MIN_EPOCHS` / `MIN_SPAN_S` | 4 / 12.0 s | `config/constants.py` |
| `_MERGE_DIST_KM` (clustering) | 6.0 km | `association.InterNodeAssociator.format_track_pairs_for_solver` (local) |
| `ASSOC_GRID_STEP_KM` | 3.0 km | `config/constants.py` |
| `_SOLVER_ALT_LAYERS_KM` | [1.5, 3, 5, 7, 9, 11] km | `services/tasks/solver.py` |

---

## 5. The solver gate stack

The centerpiece: every candidate from either lane, once dequeued from
`solver_queue`, runs through `_process_solver_item`
(`services/tasks/solver.py`) as a strict, ordered chain. A failure at
any gate stops the chain, bumps a counter, and (from 6.5 onward) writes a
named record to solve history.

**6.2 claims on publication, not on admission.** The suppression rule is
"this aircraft is already on the map at this width, at every track it is
built from" — so `_resolve_slot_covered` only *reads* the claims, and
`_record_resolve_slot` takes them from the publish path, with the
**post-trim survivors** (`result["source_track_ids"]`, rebuilt from the
surviving `track_ids_by_node`). Claiming on admission instead meant a
candidate that never reached the map still blacked out every later candidate
sharing any of its track ids for the full 12 s — including *other aircraft's*,
since tracker track ids are shared across the association candidates of
different aircraft (the same finding behind `_supersession_match`'s spatial
guard; see Caveats). Live that ran at ~1 537 skips per 646 dark attempts per
30 min: more candidates suppressed than solved, by a factor of two. The price
of the split is that the check no longer claims under the same lock, so two
workers can now both solve duplicates that arrived together; that costs one
extra solve and is resolved downstream by keying and supersession, which
handle exactly this case already.

```mermaid
flowchart TD
    deq["Dequeue (s_in, node_cfgs, enqueued_at)"]
    deq --> g61{"6.1 Staleness<br/>age_s > _SOLVER_MAX_QUEUE_AGE_S 45.0s?"}
    g61 -->|"yes"| f61["solver_stale_drops<br/>(no history record)"]:::inert
    g61 -->|"no"| g62{"6.2 Re-solve suppression<br/>_resolve_slot_covered (pure)?"}
    g62 -->|"yes"| f62["solver_resolve_skips (+_dark)<br/>+ skip record with blockers"]:::inert
    g62 -->|"no"| g63["6.3 Solve dispatch:<br/>no guess -> bare solve_fn;<br/>n>=3 -> consensus? then<br/>_solve_best_altitude (sweep);<br/>n=2 -> _solve_best_altitude_n2<br/>(single altitude)"]
    g63 -->|"exception"| f63["solver_failures +<br/>solver_fail_exception,<br/>result=None"]:::inert
    g63 --> g64{"6.4 Trim & resolve (recovery):<br/>guess AND n>=4 AND<br/>rms_delay > 3.0us?"}
    g64 -->|"yes"| trim["_trim_and_resolve:<br/>drop worst residual node,<br/>up to 4 rounds,<br/>1.5x factor, min 3 nodes"]
    trim --> g65
    g64 -->|"no"| g65{"6.5 rms_delay gate<br/>> SOLVER_RMS_DELAY_MAX_US 3.0us?"}
    g65 -->|"yes"| f65["solver_fail_rms_delay<br/>history: rejected_rms_delay"]:::inert
    g65 -->|"no"| g66{"6.6 rms_doppler gate<br/>> 200.0 Hz (60.0 Hz at n=3)?"}
    g66 -->|"yes"| f66["solver_fail_rms_doppler<br/>history: rejected_rms_doppler"]:::inert
    g66 -->|"no"| g67{"6.7 Beam/range/FOV gate<br/>EVERY contributing node"}
    g67 -->|"any node fails"| f67["solver_fail_beam<br/>history: rejected_beam<br/>(per-node diagnostics)"]:::inert
    g67 -->|"no"| g68{"6.8 Displacement gate<br/>(only with initial_guess)<br/>haversine(anchor, solve)<br/>> _MAX_DISPLACEMENT_KM 2.0km?"}
    g68 -->|"yes"| f68["solver_fail_displacement<br/>history: rejected_displacement"]:::inert
    g68 -->|"no"| g69{"6.9 n=2 chi2 confirmation<br/>(N2_TRACK_ASSOCIATION=True,<br/>n==2): chi2 > 2.0<br/>or unavailable?"}
    g69 -->|"yes"| f69["n2_unconfirmed<br/>history: n2_unconfirmed"]:::inert
    g69 -->|"no / n!=2"| g610{"6.10 n=2 track-pair arbitration<br/>_claim_track_pair:<br/>best-ever-chi2 high-water,<br/>60s TTL — outbid?"}
    g610 -->|"yes"| f610["n2_unconfirmed<br/>history: n2_outbid"]:::inert
    g610 -->|"no"| pass["PASS -> Publication (section 6)"]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

**Consensus sub-branch** (only n>=3, `initial_guess` present,
`SOLVER_CONSENSUS_MODE != off`, folded into gate 6.3):

```mermaid
flowchart TD
    c0["n>=3, has initial_guess,<br/>SOLVER_CONSENSUS_MODE != off"]
    c0 --> c1["_consensus_select -><br/>retina_geolocator.consensus.select_consensus<br/>(via pool)"]
    c1 --> c2{"exception?"}
    c2 -->|"yes"| ce["fallback_error,<br/>original s_in unchanged"]:::inert
    c2 -->|"no"| c3{"result None?"}
    c3 -->|"yes"| ca["fallback_abstained,<br/>original s_in unchanged"]:::inert
    c3 -->|"no"| c4{"< _CONSENSUS_MIN_NODES 3?"}
    c4 -->|"yes"| cs["fallback_small,<br/>original s_in unchanged"]:::inert
    c4 -->|"no"| c5{"mode == shadow?"}
    c5 -->|"yes"| csh["shadow_selected,<br/>s_in unchanged"]:::inert
    c5 -->|"no, active"| ca2["selected: s_in filtered<br/>to corroborated subset"]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

`SOLVER_CONSENSUS_MODE` is `off` in production (see the mode-flag table in
[`architecture.md`](architecture.md#feature-gates)), so in practice
this sub-branch never reaches `active` outside staging.

**Delay-and-Doppler cross-check** (`initial_guess` present,
`SOLVER_CROSSCHECK_MODE=shadow`; between 6.2 and 6.3, after epoch alignment
and ahead of consensus). Association pairs tracks across nodes on delay alone,
so a candidate often carries a node that is tracking a different aircraft.
`_crosscheck_shadow` asks which of the candidate's nodes see one aircraft, in
one extra pool call to `retina_geolocator.crosscheck.select_crosscheck`
(`libs/retina-geolocator/retina_geolocator/crosscheck.py`):

1. Every pair of the candidate's own nodes generates exact position
   hypotheses: the pair's two delay ellipsoids are cut at each rung of an
   altitude ladder (0.3 to 13.8 km in 0.3 km steps), and the crossings come
   from one quartic.
2. A hypothesis is supported by the nodes whose delay fits it. The candidate's
   pool measurements vote here and can be adopted, but never generate
   hypotheses.
3. The largest supported sets are refined with altitude free. Each node must
   then fit on delay (`SOLVER_CROSSCHECK_DELAY_GATE_US`) and on Doppler against
   one near-level velocity (`SOLVER_CROSSCHECK_DOPPLER_GATE_HZ`); the worst
   node is dropped until the set passes or falls below three.

Three delays always meet somewhere when altitude is free, so a three-node
candidate cannot be tested on delay: Doppler is its spare equation. A two-node
candidate therefore counts as corroborated only when
`SOLVER_CROSSCHECK_MIN_WIDEN` nodes agree in all. The stage needs at least
three measurements to compare, pool measurements included, so a two-node
candidate is judged only when its pool has another node.

There is no acting mode. The verdict is recorded as `crosscheck_meta` on every
solve-history record of a candidate the stage ran on — published, rejected or
unconverged — and nothing downstream reads it: the solve, pool adoption,
trimming and every gate see the candidate exactly as it arrived.

| `crosscheck_meta.outcome` | Meaning | Counters (`solver_crosscheck_*`) |
|---|---|---|
| `agreed` | three or more nodes fit one aircraft on delay and Doppler | `runs`, `agreed`; `would_strip` when a candidate node is left out, `would_adopt` when a pool node is taken in |
| `pair_uncorroborated` | a two-node candidate with fewer than `SOLVER_CROSSCHECK_MIN_WIDEN` agreeing nodes in all | `runs`, `uncorroborated` |
| `no_agreement` | no three nodes fit one aircraft | `runs`, `no_agreement` |
| `abstained` | the stage declined to judge (a node listed twice, or fewer than three usable measurements) | `fallback` |
| `error` | the stage raised; the candidate carries on to the solve | `fallback` |

The rest of `crosscheck_meta`: `node_ids` (the agreeing set), `input_node_ids`,
`pool_node_ids`, `dropped_node_ids`, `adopted_node_ids`; the set's `lat`,
`lon`, `alt_km` and `speed_ms`; `node_residuals`
(`{node: [delay_us, doppler_hz]}` for every candidate node, in the set or
not) with `max_delay_res_us` and `max_doppler_res_hz`; `n_pairs`,
`n_candidates`; the `delay_gate_us` and `doppler_gate_hz` in force; and
`elapsed_ms`.

The gate defaults are the tolerances 6.5 and 6.6 already apply to a finished
solve (3.0 us, and the 60 Hz three-node ceiling). Against simulator noise
1 us / 20 Hz did better; what real receivers need is not known, and
`node_residuals` is recorded so the gates can be set from live data. On the
simulator bench the stage costs about 13 ms median and 65 ms p95 per
candidate.

### The LM itself

`solve_multinode` — `libs/retina-geolocator/retina_geolocator/multinode_solver.py`,
invoked through the process pool via `_pool_solve_multinode`
(`services/tasks/solver_pool.py`).

```mermaid
flowchart TD
    m0{"len(measurements) < 2?"}
    m0 -->|"yes"| mNone["return None"]:::inert
    m0 -->|"no"| m1["Altitude PINNED from<br/>initial_guess.alt_km;<br/>state = [x,y,vx,vy,vz]"]
    m1 --> m2["x0 seed clipped +/- _V_BOUND_MS 300 m/s"]
    m2 --> m3["Bounds: position +/-60km,<br/>horiz vel +/-300m/s,<br/>vz +/-_VZ_BOUND_MS 20m/s"]
    m3 --> m4["least_squares(trf, loss=huber,<br/>f_scale=1.0, max_nfev=200,<br/>ftol/xtol=1e-8), analytic Jacobian"]
    m4 --> m5["Residuals SNR-weighted:<br/>weight = min(snr/10,3.0) or 1.0,<br/>divided by SIGMA_DELAY_US 0.1<br/>/ SIGMA_DOPPLER_HZ 2.0"]
    m5 --> m6{"not success AND cost > 1000?"}
    m6 -->|"yes"| mNone2["return None"]:::inert
    m6 -->|"no"| m7["vz_saturated if vz on bound;<br/>rms recomputed unweighted;<br/>cov_en_km2 from s^2(J^T J)^-1"]

    m7 --> alt{"n_nodes >= 3?"}
    alt -->|"yes"| mode{"SOLVER_ALT_MODE"}
    mode -->|"sweep (default)"| sweep["_solve_best_altitude:<br/>calls the LM once per layer in<br/>_SOLVER_ALT_LAYERS_KM,<br/>min rms_delay wins"]
    mode -->|"free"| freealt["_solve_best_altitude:<br/>ONE pool call to<br/>solve_multinode_multistart,<br/>SOLVER_FREE_ALT_STARTS start<br/>layers (1 by default), z solved"]
    alt -->|"no, n=2"| single["_solve_best_altitude_n2:<br/>one LM call at the<br/>association altitude"]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

#### `SOLVER_ALT_MODE` — how the n>=3 solve gets its altitude

`solve_multinode` pins altitude from `initial_guess.alt_km`, so the fix is only
as good as the altitude the caller found for it. `sweep`, the default, searches
the six fixed layers of `_SOLVER_ALT_LAYERS_KM` — 2 km apart, so the pin is
systematically up to 1 km wrong. On noise-free replay of this fleet's geometry
that quantisation alone left `rms_delay` at a 1.76 us median against the 3.0 us
gate at 6.5, while a solve at the true altitude reaches 0. Most of the gate's
budget is spent on the ladder, and the residual left over gets blamed on nodes:
trimming (6.4) drops measurements that were never the problem.

`free` instead calls `solve_multinode_multistart`, which runs the LM with
altitude as a sixth unknown (state `[x, y, z, vx, vy, vz]`, z bounded
0.05–20 km, the `vz` bound unchanged) from `SOLVER_FREE_ALT_STARTS` start
layers, keeping the lowest `rms_delay`. It is also cheaper: **one** process-pool
round trip per candidate instead of six, each of which pickles the node configs
the input needs.

`SOLVER_FREE_ALT_STARTS` defaults to **1** — the layer nearest the association
guess, or the guess altitude itself when that came from ADS-B and was spliced
into the ladder (the same splice the sweep does). Freeing z removes the
ladder's quantisation but not the LM's locality, and extra starts are what
would stop a solve settling on the wrong side of a bistatic ellipse; on this
fleet's geometry they had almost nothing to stop. Over a 20-minute window of
1019 free-mode solves on test, the three starts' `rms_delay` differed by more
than 0.1 us in **13** of them, and the nearest-layer start was more than 0.5 us
worse than the best start in **2** — ~0.2% of solves helped, at three times the
solver CPU, while the pool is the binding constraint (~1.7 attempts/s against a
2.0 s average latency on two workers). Set it above 1 for a geometry where that
locality does bite; `_free_alt_starts` clamps it into `[1, len(layers)]` and
values above 1 give the same neighbour window as before, so `3` restores the
original behaviour exactly.

At n=2 the mode is inert — four residuals cannot support six unknowns, so the
geolocator pins altitude regardless and `_solve_best_altitude_n2` is unchanged.
Trimming re-solves through `_solve_best_altitude`, so a trim round inherits
whichever mode its first solve used.

Both modes stamp `altitude_mode` (`"free"` / `"pinned"`) on every
`mlat_solve_history` record, published or rejected; `free` adds `alt_starts_km`,
`alt_start_rms_us` (each start's residual) and `z_saturated` (the altitude
analogue of `vz_saturated` — z stopped on a bound rather than converging, so
`alt_m` is the bound and not a fit). That is the comparison channel: deploy one
mode per environment and read the two lanes' `rms_delay` and `gt_error_km` off
`/api/test/mlat-history`.

| Mode | Pool calls per n>=3 candidate | Altitude |
|---|---|---|
| `sweep` (default) | 6 (one per layer) | quantised to the nearest layer |
| `free` | 1 (`SOLVER_FREE_ALT_STARTS` starts inside it, 1 by default) | solved, 0.05–20 km |

| Constant | Value | Defined in |
|---|---|---|
| `_SOLVER_MAX_QUEUE_AGE_S` (6.1) | 45.0 s | `services/tasks/solver.py` |
| `SOLVER_RESOLVE_INTERVAL_S` (6.2) | 12 s (0 disables) | `services/tasks/solver.py` (`_SOLVER_RESOLVE_INTERVAL_S`, `_resolve_slot_covered`, `_record_resolve_slot`) |
| `_TRIM_MAX_ROUNDS` / `_TRIM_RESID_FACTOR` / `_TRIM_MIN_NODES` (6.4) | 4 / 1.5 / 3 | `services/tasks/solver.py` |
| `SOLVER_RMS_DELAY_MAX_US` (6.5) | 3.0 us | `services/tasks/solver.py` (`_SOLVER_RMS_DELAY_MAX_US`) |
| `_SOLVER_RMS_DOPPLER_MAX_HZ` (6.6) | 200.0 Hz (hardcoded), n≠3 | `services/tasks/solver.py` |
| `SOLVER_N3_RMS_DOPPLER_MAX_HZ` (6.6) | 60.0 Hz, n=3 only (post-trim count; the exactly-determined 3-node fit leaves ~0 Hz unless it is a two-aircraft cluster) | `services/tasks/solver.py` (`_SOLVER_N3_RMS_DOPPLER_MAX_HZ`, `_rms_doppler_max_hz`) |
| `_MAX_DISPLACEMENT_KM` (6.8) | 2.0 km | `services/tasks/displacement_caps.py` |
| `N2_CONFIRM_CHI2_MAX` (6.9) | 2.0 | `config/constants.py` |
| `_TRACK_CLAIM_TTL_S` (6.10) | 60.0 s | `services/tasks/solver.py` |
| `_CONSENSUS_MIN_NODES` | 3 | `services/tasks/solver.py` |
| `SOLVER_CROSSCHECK_DELAY_GATE_US` / `SOLVER_CROSSCHECK_DOPPLER_GATE_HZ` (cross-check) | 3.0 us / 60.0 Hz | `services/tasks/solver.py` (`_CROSSCHECK_DELAY_GATE_US`, `_CROSSCHECK_DOPPLER_GATE_HZ`) |
| `SOLVER_CROSSCHECK_MIN_WIDEN` (cross-check, two-node candidates) | 4 | `services/tasks/solver.py` (`_CROSSCHECK_MIN_WIDEN`) |
| `_SIGMA_DELAY_US` / `_SIGMA_DOPPLER_HZ` | 0.1 / 2.0 | `multinode_solver.py` |
| `_V_BOUND_MS` / `_VZ_BOUND_MS` | 300.0 / 20.0 m/s | `multinode_solver.py` |

---

## 6. Publication and output

```mermaid
flowchart TD
    ok["All gates 6.1-6.10 passed"]
    ok --> book["solver_successes, solver_total_solved,<br/>latency; alert if > 30s"]
    book --> hexassign["result.adsb_hex = s_in.adsb_hex<br/>when present"]
    hexassign --> anom["_collect_track_anomalies<br/>(dark solves restricted to<br/>ARC_ONLY_ANOMALY_ALLOWLIST)"]
    anom --> velad{"CV velocity adoption:<br/>n_epochs>=4 AND<br/>chi2_per_dof <= CV_VEL_ADOPT_CHI2_MAX 5.0?"}
    velad -->|"yes"| cv["vel_source = cv_fit"]
    velad -->|"no"| slv["vel_source = solve"]
    cv --> untrust
    slv --> untrust["vel_untrusted =<br/>vz_saturated OR<br/>(vel_source==solve AND n<=3)"]

    untrust --> lock["under state.multinode_tracks_lock"]
    lock --> ident{"multinode_key_decision"}
    ident -->|"1. adsb_hex present"| kADSB["mn-adsb-hex"]
    ident -->|"2. anchor_key mn-dark-*,<br/>live, within 6.0km"| kAnchor["reuse anchor key"]
    ident -->|"3. DR proximity scan,<br/>-10s<=dt<=60s (signed DR), best d/gate_km<br/>gate = 6.0 + 0.13*max(dt,0) km, cap 12.0"| kDR["reuse best-scoring mn-dark-*"]
    ident -->|"4. none match"| kMint["mint mn-dark-ts-lat-lon"]

    kADSB --> smooth["track_filter.smooth_solve<br/>(TRACK_SMOOTHER: kf/ewma/off)"]
    kAnchor --> smooth
    kDR --> smooth
    kMint --> smooth
    smooth --> latch["anomaly latch vs previous entry"]
    latch --> supersede{"Supersession: other key sharing<br/>a source track id —<br/>_supersession_match?"}
    supersede -->|"DR into gate_km,<br/>or its ids subset this solve's"| popped["entry popped,<br/>EWMA/KF state dropped,<br/>solve_count carried forward<br/>(mn_superseded)"]
    supersede -->|"neither"| blocked["kept — shared id is<br/>cross-aircraft contamination<br/>(mn_superseded_blocked)"]:::inert
    popped --> coast
    blocked --> coast
    coast{"minted key AND MN_STALE_COAST_ENABLED:<br/>_stale_coast_candidate —<br/>the hard-turn re-key supersession<br/>cannot see (no shared id, and its<br/>DR is what the turn broke)"}
    coast -->|"an mn-dark-* key 4-60s old whose RAW<br/>last solve is within min(10km, 350*dt+2km)<br/>and 1000m of this RAW solve, AND turn<br/>evidence: dark_follow dropped it, or<br/>KF manoeuvre level > 0.3"| retire["nearest candidate retired:<br/>track_histories transplanted onto<br/>the new hex, solve_count /<br/>max_n_nodes / recent_track_ids /<br/>anomaly latch carried, KF NOT,<br/>result.predecessor_key set<br/>(mn_stale_coast_retired)"]
    coast -->|"no candidate"| store["state.multinode_tracks[key] = result"]
    retire --> store
    store --> archive["track-archive buffer append"]
    archive --> claimslot["_record_resolve_slot:<br/>claim the POST-TRIM survivors<br/>for _SOLVER_RESOLVE_INTERVAL_S"]
    claimslot --> histpub["_record_solve_history: published"]

    histpub --> feed["build_combined_aircraft_json<br/>(1 Hz flush)"]
    feed --> gExpiry{"entry expiry:<br/>mn-adsb-* age_s > 60s,<br/>mn-dark-* age_s ><br/>MN_DARK_EXPIRY_S 30.0s?"}
    gExpiry -->|"yes"| dropExpired["popped from<br/>state.multinode_tracks,<br/>anomaly hex discarded"]:::inert
    gExpiry -->|"no"| gN2{"n=2 display gate:<br/>solve_count < MN_N2_MIN_SOLVES 2?"}
    gN2 -->|"yes"| retainN2["retained, not rendered"]:::inert
    gN2 -->|"no"| gOneshot{"n>=3 one-shot:<br/>solve_count==1 AND<br/>age_s > MN_ONESHOT_TTL_S 15.0s?"}
    gOneshot -->|"yes"| dropOneshot["not rendered"]:::inert
    gOneshot -->|"no"| dr["dead reckoning,<br/>capped MN_DR_CAP_S 15.0s,<br/>then holds"]
    dr --> dedup["dedup_aircraft:<br/>rank by _DEDUP_SOURCE_RANK,<br/>3.0km / 2000ft gate"]
    dedup --> out["aircraft.json + WebSocket -> map"]

    classDef inert fill:#eee,stroke:#999,color:#888,stroke-dasharray: 4 3
```

`position_source` values on feed entries:

| Value | Set at | Meaning |
|---|---|---|
| `multinode_solve` | `aircraft_feed.multinode_to_aircraft` | published multi-node solve |
| `solver_adsb_seed` | `track_gates.track_entry` | single-node LM with fresh ADS-B fix |
| `solver_single_node` | `track_gates.track_entry` | single-node LM, no ADS-B |
| `single_node_ellipse_arc` | `track_gates.track_entry` | overwrites either when an ambiguity arc exists — displayed point is the arc midpoint |
| `adsb_single_node` | `aircraft_feed._claimed_adsb_entries` | exactly one node claiming the hex within `CLAIMED_DISPLAY_FRESH_S`; position is the newest claimed ADS-B fix dead-reckoned to the feed's now, dropped once that fix is older than `CLAIMED_DISPLAY_MAX_FIX_AGE_S`; the entry carries the node's full ambiguity arc |
| `adsb_multi_node` | `aircraft_feed._claimed_adsb_entries` | two or more nodes claiming the hex and no `mn-adsb-<hex>` entry on the map this build (every n=2 known-lane solve gated off); same position rule, `n_nodes` + `contributing_node_ids`, no arc. Never emitted beside that hex's published solve |
| `known_lane_truth_match` / `known_lane_ghost` | `known_lane._record_accuracy` | accuracy-sample-only, not a feed entry |

One optional field rides alongside them. A dark `multinode_solve` entry whose
key was minted to retire a coasting predecessor (the `coast` branch above)
carries **`predecessor_hex`**, the retired key's hex. The backend has already
moved that hex's `track_histories` onto the new one, so `recent_positions` is
continuous without it; the field exists for a client keeping its own per-hex
history — `LiveAircraftMap`'s `solveTrailsRef` — which otherwise cannot know
the two hexes are one aircraft. It is absent on every other entry, and it does
not reach the Parquet archive, which writes a fixed schema.

| Constant | Value | Defined in |
|---|---|---|
| `_MN_ASSOC_MAX_DIST_KM` / `_MN_ASSOC_MAX_AGE_S` (identity step 2/3) | 6.0 km / 60.0 s | `services/tasks/multinode_identity.py` |
| `_MN_ASSOC_MAX_NEG_DT_S` (step 3 and supersession — how far the matched entry's measurement epoch may be AFTER the solve's own; the entry is then dead-reckoned BACKWARDS over the signed dt, with no drift allowance because `_mn_assoc_gate_km` clamps dt at 0) | 10.0 s | `services/tasks/multinode_identity.py` |
| `_MN_ASSOC_DRIFT_KM_PER_S` / `_MN_ASSOC_MAX_DIST_CAP_KM` (step 3 only — the gate grows with the matched entry's age) | 0.13 km/s / 12.0 km | `services/tasks/multinode_identity.py` |
| Supersession gate (`_supersession_match`) — the same age-scaled `_mn_assoc_gate_km` and the same signed dt window (`_MN_ASSOC_MAX_NEG_DT_S`..`_MN_ASSOC_MAX_AGE_S`) as step 3, applied to the solve's RAW position | 6.0 + 0.13·dt km, cap 12.0 / −10.0..60.0 s | `services/tasks/multinode_identity.py` |
| `CV_VEL_ADOPT_CHI2_MAX` | 5.0 | `config/constants.py` |
| `MN_N2_MIN_SOLVES` | 2 | `config/constants.py` |
| `MN_ONESHOT_TTL_S` | 15.0 s | `config/constants.py` |
| `MN_DR_CAP_S` (dead-reckoning horizon past the last solve; the entry then holds its last DR'd point) | 15.0 s | `config/constants.py` |
| `MN_DARK_EXPIRY_S` (entry expiry, `mn-dark-*` only — `mn-adsb-*` keeps 60 s) | 30.0 s | `config/constants.py` |
| `MN_STALE_COAST_ENABLED` (mint-time retirement of a coasting key; `0` disables) | on | `config/constants.py` |
| `MN_STALE_COAST_MIN_S` / `MN_STALE_COAST_MAX_S` (candidate solve-age band — below the floor the key is being tracked, not coasted) | 4.0 / 60.0 s | `config/constants.py` |
| `MN_STALE_COAST_MAX_KM` / `MN_STALE_COAST_VMAX_MS` / `_MN_STALE_COAST_BASE_KM` (raw-to-raw gate, `min(max_km, vmax·dt + base)`) | 10.0 km / 350 m/s / 2.0 km | `config/constants.py`, `services/tasks/multinode_identity.py` |
| `MN_STALE_COAST_MANOEUVRE` (KF manoeuvre level above which the filter counts as turn evidence) | 0.3 | `config/constants.py` |
| `_DEDUP_SOURCE_RANK` order | multinode_solve 0 < adsb_single_node = adsb_multi_node 1 < solver_adsb_seed 2 < solver_single_node 3 < single_node_ellipse_arc 4 | `services/feed_helpers.py` |
| `CLAIMED_DISPLAY_FRESH_S` | 5.0 s | `config/constants.py` |
| `CLAIMED_DISPLAY_MAX_FIX_AGE_S` (= `CAL_MAX_ADSB_AGE_S`) | 10.0 s | `config/constants.py` |
| Claim history (`state.known_claim_history`, `/api/test/mlat-history?kind=claims`) | 30 min / 20 000 records | `core/state.py` |
| Dedup proximity / altitude gate | 3.0 km / 2000 ft | `services/feed_helpers.py` (`_DEDUP_PROXIMITY_KM`, `_DEDUP_ALT_GATE_FT`) |
| `AIRCRAFT_FLUSH_INTERVAL_S` | 1.0 s | `config/constants.py` |
| `DISPLAY_STALE_TRACK_S` / `GATE_MAX_HOLD_S` | 15 s / 10 s | `config/constants.py` |

---

## 7. Reading the pipeline from outside

Three endpoints answer questions about the two lanes, and each has a shape
worth knowing before it is trusted.

**`/api/test/mlat-history`** dumps solve records. Both lanes write their own
deque (`state.mlat_solve_history`, `state.mlat_solve_history_known`) and every
reader merges them. `?lane=dark|known|adsb|all` narrows the answer;
`?limit=` (default 1 000, max 5 000) is applied **per lane**, so a known-lane
burst can never push dark records out of the response — the flat cap that
preceded it left a 30 min request holding only the newest ~6 min of dark
records, which reads exactly like a quiet dark lane. `lane_counts` is
reported pre-cap so a truncated `records` list is legible.
`?kind=resolve_skips` dumps a different store entirely — see below.

**`/api/test/solver-stats`** is the Solver Report panel's source. Its funnel,
error percentiles, ghosts, fragmentation, `contamination` and `resolve_skips`
are all the DARK lane; `lane_split` gives the per-lane record counts and
`known_lane` that lane's own numbers.

| Block | Says | Watch for |
|---|---|---|
| `contamination` | Of the dark records that matched ground truth, how many carried a node that could not see the aircraft (`foreign_node_ids` on the record; verdict is the associator's own `_point_in_beam`, the same gate known-lane claiming uses) | `pct` is the live version of the offline ~60 % the cluster-splitting work exists to move. Records with no GT match, or no registered geometry for any contributing node, are **out of the denominator** — abstention, not innocence |
| `crosscheck` | What the delay-and-Doppler cross-check (§5) would have done. `since_boot` holds its counters; `window` is read off the `crosscheck_meta` on the window's records: `outcomes`, `would_strip`, `would_adopt`, `elapsed_ms`, `vs_contamination` (its verdict against the `contamination` block's foreign-node stamp, dark records only) and `residuals` (per-node delay and Doppler residual percentiles against the agreeing set's fit) | `vs_contamination.contaminated.foreign_kept` is a contaminated candidate it would pass with the foreign node still in; `clean.node_dropped` is a clean one it would cost a node. `no_agreement` and `uncorroborated` are counted on both sides: the first means no three nodes fit one aircraft, the second only that a two-node candidate found too few supporters to be widened. A gate has to sit above `residuals.genuine`'s tail and below `residuals.foreign`'s low percentiles. Ground truth exists for simulated nodes only, so real receivers are read from `residuals.adsb_real`. `window` counts only records written while the mode is `shadow` |
| `resolve_skips` | Candidates the re-solve suppression refused in this window, from `state.solver_resolve_skips_recent`, with the claims that blocked each one | `attempts_ratio` is all-lane skips over DARK attempts. It read ~2.4 while 6.2 claimed on admission; with the claim on publication it should sit at or below 0.5. The deque holds 500 entries against a live rate of tens per minute, so read `window_effective_minutes` before reading `total` as a window count |
| `counters.resolve_skips_dark` | Dark share of the since-boot skip counter | — |
| `counters.node_frames_rate_limited` | Frames `NODE_FRAME_MIN_INTERVAL_S` refused before the tracker saw them (Gate B in §2) | Not the same event as `/api/admin/metrics`' `frames_dropped`, which is `frame_queue` saturation and normally reads zero |

A skip is deliberately **not** a solve-history record: skips outrun dark
records roughly two to one on the live fleet, so writing them into
`mlat_solve_history` would evict exactly the solves an investigation needs.
They are also not counted as attempts or rejects — a skipped candidate never
reached a solve.

---

## Caveats

- **A shared source track id does not identify an aircraft.** Single-node
  tracker track ids are reused across the association candidates of different
  aircraft: in a 6-minute live window, 74 of 178 track ids appeared in
  published solves of more than one ground-truth aircraft. Supersession
  therefore treats the shared id only as a cheap prefilter and requires
  `_supersession_match` to agree — the old entry dead-reckons inside the
  age-scaled gate, or its source track ids are a non-empty subset of the new
  solve's (identical inputs, which is the anchor-merge case). Before that
  guard, 36 of 44 supersessions popped a different aircraft's key and dark
  keys churned at 7.4/min with a 7 s median lifetime (2.4/min and 33 s before
  the dark publish rate rose); replayed over the same 139 live solves the
  guard cuts mints 47 → 22 and cross-aircraft pops 36 → 7.
  `mn_superseded` / `mn_superseded_blocked` in `/api/test/solver-stats`
  (`fragmentation`) and `superseded_keys` / `superseded_blocked` on each
  published `mlat_solve_history` record are how this is watched.
- **A displayed dark entry is only as good as its solve age, and the budgets
  say so.** Measured on the test droplet over 20 minutes (dark multinode feed
  entries against ground truth): median position error 1.05 km under 3 s of
  solve age, 1.21 km at 3–8 s, 1.50 km at 8–15 s, 2.02 km at 15–30 s (7% more
  than 5 km off), and 3.99 km at 30–60 s (12% of all displayed dark entries,
  32% more than 5 km off). `MN_DR_CAP_S` (15 s) and `MN_DARK_EXPIRY_S` (30 s)
  are cut at that curve's two knees. Both were looser — a 30 s cap and a flat
  60 s expiry — from when the solver refused to re-solve the same tracks inside
  `SOLVER_RESOLVE_INTERVAL_S` = 12 s and the extra window bought coverage; a
  dark aircraft now re-solves every 1–3 s while it is tracked, so a 15 s gap is
  a lost track rather than a cadence gap and extrapolating it only invents
  motion. `mn-adsb-*` entries keep the 60 s expiry: a transponder hex anchors
  them, so the same gap is the ADS-B feed breathing. The frontend's matching
  budgets are `DR_ICON_HIDE_DISTANCE_DARK_M` (3 km) and
  `DR_ICON_MAX_AGE_DARK_S` (12 s), which withdraw the icon — and with it the
  uncertainty disc, which since 2026-09-06 is the last solve's accuracy drawn
  at `solve_lat`/`solve_lon`, no longer grows with solve age, and is drawn at
  the **68%** radius rather than 95% (dark error is heavy-tailed, so an honest
  95% ring on a good solve is ~13x its median error; the detail panel quotes
  both). The dark lane has its own 68%-calibrated sigma floors —
  2100/850/240 m for n=2/3/>=4 — instead of the old flat 1.5x gain on the
  known-lane floors (`docs/design-notes/2026-09-05-solve-uncertainty-disc.md`).
- **Node-trust residuals are measure-only.** `node_bias.py` computes them but
  nothing in the solver consumes them yet (`node_bias.py` module docstring).
- **`docs/pipeline.md` §3 is stale.** It predates the known lane and the
  process-pool inline fallback; this doc supersedes it for both topics.
- **The bottom-up doppler gate is inert.** `doppler_gate_hz` in the dark
  lane's coarse pairing step is defined but the grid gate is delay-only in
  practice (`association.compute_overlap_zone`'s `doppler_gate_hz`).
- **Production runs with every mode flag off** except `KNOWN_LANE_MODE`, which
  it and staging set to `shadow` in their compose overlays while the
  adsb-service claim fallback is measured; the code default, `binding`, is what
  the test droplet runs. The in-repo statement of what each environment sets is
  [`architecture.md`](architecture.md#feature-gates); the other values live in
  the gitignored `backend/.env` on each host, not in this repo.
