"""Centralised constants shared across the RETINA backend.

Import from here instead of scattering magic numbers through services.
Values that are tunable per-deployment stay as env vars (FRAME_WORKERS,
SOLVER_WORKERS, etc.) — this file holds compile-time constants and the small
pure helpers that operate on them.

retina_tracker YAML config stays separate (loaded at runtime via config.yaml).
"""

import logging
import math
import os
from datetime import datetime, time
from typing import NamedTuple

from core.env_parsing import parse_comma_list

# ── Physics ──────────────────────────────────────────────────────────────────
C_KM_US = 0.299792458  # Speed of light (km/µs)
R_EARTH_KM = 6371.0  # Mean Earth radius (km)
FT_TO_M = 0.3048  # Feet → metres
KNOTS_TO_MS = 0.514444  # Knots → metres per second

# ── Field coercion ───────────────────────────────────────────────────────────


def is_num(v) -> bool:
    """True when v is a finite number and arithmetic on it is meaningful.

    The complement of as_num()'s fallback: a field this rejects carries no
    measurement, so a truth comparison must drop the sample rather than score
    against the substituted 0.0.
    """
    return isinstance(v, (int, float)) and math.isfinite(v)


def as_num(v) -> float:
    """0.0 for anything that isn't a finite number (ADS-B's "ground", None, NaN).

    tar1090 reports alt_baro as the literal string "ground" for aircraft on the
    ground.  Coerce before any arithmetic on a raw ADS-B field.  Sound for a
    solver seed; use is_num() where the value is compared against truth.
    """
    return float(v) if is_num(v) else 0.0


# ── Association gates ────────────────────────────────────────────────────────
DELAY_MATCH_THRESHOLD_US = 15.0  # Bistatic delay tolerance for matching
ASSOC_GRID_STEP_KM = 3.0  # Overlap zone grid resolution (km)


def _assoc_alt_layers_km() -> tuple[float, ...]:
    """Altitude layers (km) the overlap grid is precomputed on.

    An n=2 solve is exactly determined in (x, y) once altitude is pinned, so
    its position error IS its altitude error, and that altitude comes from
    here — the associator picks the best grid point and a delay-residual
    weighted mean altitude across these layers.  Measured on a 20-minute test
    capture against ground truth: n=2 solves had a median altitude error of
    1.46 km (p90 5.25) and a position error of 1.61 km when the altitude
    landed within 1 km of truth against 2.71 km when it did not.

    The obvious fix — a finer ladder — was tried and measured, and it does
    not help.  With 1 km steps from 1 to 12 km (two 20-minute captures against
    the six-layer baseline, synthetic traffic only): n=2 attempts tripled
    (170 -> 548 per capture) and the extra attempts were almost all
    beam-rejected; the population of n=3 solves whose pool nodes all failed
    adoption grew from 3-6 to 24-28 per capture at ~2.7 km error; and the
    inherited-altitude n=3 solves (see solver.py's _inherit_key_altitude)
    came out at 1.2-1.6 km against 0.36 km with the six layers, because the
    donors' own altitudes had been solved from worse initial guesses.  The
    guess is a weighted MEAN across layers, so a denser ladder does not make
    it land nearer a layer; it makes more low-residual layers tie.

    So the default stays the library's six layers (1.5, 3, 5, 7, 9, 11), and
    the ladder is env-overridable as a comma list (ASSOC_ALT_LAYERS_KM=
    "1,2,3,4,5,6,7,8,9,10,11,12") so the experiment can be repeated without a
    code change.  Cost is linear in the layer count and paid once per node
    pair at registration: the overlap columns are altitude-independent, so
    twelve layers emit exactly twice the grid points of six (measured per
    zone on one real pair at grid_step_km=3.0: 180 -> 360 points, 9.3 ->
    13.3 ms).  A blank or unparseable value falls back to the default rather
    than building an empty grid, which would silently disable association
    altogether.
    """
    raw = os.getenv("ASSOC_ALT_LAYERS_KM", "")
    if raw.strip():
        try:
            parsed = tuple(sorted(float(p) for p in parse_comma_list(raw)))
        except ValueError:
            parsed = ()
        if parsed:
            return parsed
    return ASSOC_ALT_LAYERS_KM_DEFAULT


ASSOC_ALT_LAYERS_KM_DEFAULT: tuple[float, ...] = (1.5, 3.0, 5.0, 7.0, 9.0, 11.0)
ASSOC_ALT_LAYERS_KM: tuple[float, ...] = _assoc_alt_layers_km()
ASSOC_MIN_INTERVAL_S = 30.0  # Per-node association rate limit (s)
ASSOC_MAX_NEIGHBORS = 50  # CPU budget cap for neighbor checks
# Track pairings emitted per association round when the constant-velocity fit
# is deferred to the solver worker, which is the production configuration.
# Distinct from the associator's inline-fit budget (8): that one bounds ~86 ms
# LM solves, this one bounds queue pressure — a _merge_epochs, a candidate
# carrying those epochs, and a solver-queue slot each.  They were the same
# number by accident, and since the fit budget only decrements when a fit runs,
# on the deferred path it silently capped pairings at 8 per node pair.
ASSOC_MAX_PAIRS_PER_ROUND = 64

# ── n=2 confirmation (track-to-track association) ────────────────────────────
# The frame path pairs confirmed single-node tracks; the solver worker runs the
# constant-velocity fit.
#
# Measured blind, track association takes the n=2-only ghost rate from 92.9% to
# 55.4% at no cost in real tracks.  The fit that makes that work is an ~86 ms LM
# solve, and running it inside the frame worker took staging to 92% frame-queue
# depth with the processor 21 s behind a 6 frame/s feed.  It now runs on the
# solver's own threads, behind its own queue and staleness drop, so the frame
# path keeps only the coarse delay gate — one BLAS contraction per node pair.
#
# This now controls only solver.py's _N2_REQUIRE_CONFIRMED — whether an n=2
# solve must carry a chi2 confirmation before its track is published.  The
# detection-level fallback it used to select has moved out of the production
# import graph entirely (retina_analytics.detection_association, reachable from
# the offline bench), so there is no second path left to switch to.
N2_TRACK_ASSOCIATION = True

# At n=2 a single-epoch solve has 5 unknowns against 4 residuals, so rms_delay
# and rms_doppler go to zero for a cross pairing exactly as for a real target
# and neither can gate it.  A pairing of two *confirmed single-node tracks*
# supplies 4K measurements against 6 unknowns instead, and the constant-velocity
# fit over them produces a real chi2.  See retina_analytics.association.
N2_CONFIRM_CHI2_MAX = 2.0  # chi2/dof ceiling for an n=2 track pairing
N2_CONFIRM_MIN_SPAN_S = 12.0  # Observation span before a pairing is fitted
N2_CONFIRM_MIN_EPOCHS = 4  # Floor on samples; span is the real gate
N2_TRACK_HISTORY_MAX = 20  # Per-node track samples fed to the fit

# How old a track's newest REAL detection may be before the track stops being
# offered to association (see services/frame_processor.confirmed_track_views).
# A COASTING track is kept alive for N_DELETE=10 frames after its last
# association, and at the fleet's 0.74-1 Hz per-node cadence that is up to ~13 s
# of dead reckoning.  confirmed_track_views hands association the track's last
# real sample, and association hands the solver that sample as if it were
# current — so an aircraft that has flown out of a node's beam keeps
# contributing a seconds-old delay to n>=3 solves.  Measured on the test
# droplet: 230 out of-cone nodes survived into published dark solves in 20 min,
# median 4 deg outside the beam edge (p90 22 deg) and 1.8 km beyond max range,
# and they are the nodes the rms trim then throws away.  0 disables the filter.
TRACK_MAX_STALE_S = float(os.getenv("TRACK_MAX_STALE_S", "3.0"))

# A 2-node track needs this many solves before it renders a plane; 1
# disables the gate.  One-shot n=2 solves were the dominant ghost source.
MN_N2_MIN_SOLVES = int(os.getenv("MN_N2_MIN_SOLVES", "2"))
# One-shot display lifetime for n>=3 solves, seconds.  A track confirmed by
# a second solve gets the normal MN_DARK_EXPIRY_S/60 s entry expiry and the
# MN_DR_CAP_S dead-reckoning cap below.
#
# The window has to outlive the wait for the confirmation it is waiting for,
# or it is not a preview window — it is a guaranteed disappearance.  A second
# solve can only come from a later association round, and association is
# rate-limited per node at ASSOC_MIN_INTERVAL_S = 30 s; live, the dark solve
# cadence is a 9 s median and a 25 s p90.  At 5 s the great majority of
# genuine n>=3 one-shots blinked out before the round that would have
# confirmed them ever ran, which reads on the map as flicker, not as caution.
# 15 s covers the median and most of the p90 while still being short of the
# entry expiry (MN_DARK_EXPIRY_S 30 s dark, 60 s assisted), so an unconfirmed
# one-shot is still withdrawn before a confirmed track would be.
MN_ONESHOT_TTL_S = float(os.getenv("MN_ONESHOT_TTL_S", "15.0"))

# How far a multinode entry may be dead-reckoned past its last solve, seconds.
# Beyond this it holds its last dead-reckoned point until the entry expires.
#
# The cap is a position-error budget, not a cadence allowance.  Measured on
# the test droplet over 20 minutes (dark multinode feed entries vs ground
# truth): median error 1.05 km under 3 s of solve age, 1.21 km at 3–8 s,
# 1.50 km at 8–15 s, then 2.02 km at 15–30 s (7% of entries more than 5 km
# off).  The knee is at 15 s, which is where the KF's learned velocity error
# starts to dominate the solve error it is extrapolating.  The old 30 s cap
# was set when a dark aircraft was re-solved every 12 s and the extra window
# bought coverage; dark solves now land every 1–3 s, so a 15 s gap is a lost
# track rather than a cadence gap, and extrapolating it only invents motion.
MN_DR_CAP_S = float(os.getenv("MN_DR_CAP_S", "15.0"))

# Entry expiry for DARK multinode tracks (mn-dark-*), seconds.  ADS-B-assisted
# entries (mn-adsb-*) keep the 60 s expiry: they are anchored to a transponder
# fix, so a gap there is the ADS-B feed breathing rather than a lost target.
#
# Same 20-minute capture: the 30–60 s age band was 12% of all displayed dark
# entries, with a 3.99 km median error and 32% more than 5 km off — an icon
# that reads as a live target while sitting kilometres from any aircraft.  At
# the current 1–3 s dark solve cadence an entry that has not re-solved in 30 s
# is a lost track, and withdrawing it is more honest than holding it.
MN_DARK_EXPIRY_S = float(os.getenv("MN_DARK_EXPIRY_S", "30.0"))

# ── Mint-time retirement of coasting dark keys ───────────────────────────────
# When a dark aircraft turns hard the KF's manoeuvre boost inflates its
# velocity sigma past DARK_FOLLOW_MAX_VEL_SIGMA_MS, the follow lane drops the
# key, and the bottom-up fix lane re-solves the aircraft and MINTS a second
# one.  Nothing retires the first: supersession needs a shared source track id
# (node tracks renumber through a turn, so there is none) and judges distance
# against the DEAD-RECKONED old position, which in a turn is being driven away
# from the aircraft on the frozen pre-turn velocity.  Measured over four
# 20-minute ground-truth captures on the test droplet (2026-09-11 to -09-15,
# 101 hard dark turns, 25 with the aircraft already displayed): 13 of the 25
# re-keyed, and 9 of those 13 (69%) left the old key drawn — median 52 s
# icon-visible, worst 321 s, median 11.3 km from the aircraft it was labelled
# as, and 7 of the 9 were RENEWED by later bottom-up solves rather than simply
# ageing out.
#
# So a minted dark key looks for the key it is replacing at mint time, on the
# evidence the turn itself leaves behind, and retires it.  The gates below are
# deliberately narrow: a wrong retirement deletes a live aircraft's key and
# its trail, which is the same damage the 2026-09-05 supersession work was
# done to stop.
#
# "0" disables the whole block; anything else leaves it on.
MN_STALE_COAST_ENABLED = (os.getenv("MN_STALE_COAST_ENABLED", "1") or "1").strip() != "0"
# Age band of the candidate's last solve, seconds.  The floor is what keeps
# this off healthy tracks: a key still being solved every 1-3 s is not being
# coasted, and an aircraft 4 km from a 1 s old entry is a neighbour, not a
# turn.  The ceiling is the dark entry expiry doubled — beyond it the old key
# has already been withdrawn from the feed and there is nothing to retire.
MN_STALE_COAST_MIN_S = float(os.getenv("MN_STALE_COAST_MIN_S", "4.0"))
MN_STALE_COAST_MAX_S = float(os.getenv("MN_STALE_COAST_MAX_S", "60.0"))
# Distance gate between the new solve's RAW position and the candidate's RAW
# last-solve position — the position the solver actually measured, never the
# dead-reckoned one, because the dead reckoning is the thing that has gone
# wrong.  Budgeted as v_max*dt + 2 km of solve error and capped: at the 60 s
# ceiling the travel term alone would be 21 km, which is most of a sector.
MN_STALE_COAST_MAX_KM = float(os.getenv("MN_STALE_COAST_MAX_KM", "10.0"))
MN_STALE_COAST_VMAX_MS = float(os.getenv("MN_STALE_COAST_VMAX_MS", "350.0"))
# Manoeuvre engagement (track_filter.manoeuvre_level, 0-1) above which the
# filter is treated as saying "this key was turning".  The KF re-arms to 1.0
# on a gate breach and decays with TRACK_KF_MANOEUVRE_TAU_S, so 0.3 is
# roughly one tau of decay after the last breach — recent enough to be this
# turn, loose enough not to need the breach and the mint in the same solve.
MN_STALE_COAST_MANOEUVRE = float(os.getenv("MN_STALE_COAST_MANOEUVRE", "0.3"))

# Quality gate for adopting the constant-velocity fit's velocity into a
# published solve, in place of the single-epoch Doppler solution (see
# solver.py's _resolve_cv_fit / velocity adoption in _process_solver_item).
# Velocity is Doppler-determined — one projection per node — so n=2 is
# underdetermined and n=3 exactly determined, and single-epoch noise maps
# straight into the vector; the CV fit ties the whole observation window to
# one constant-velocity trajectory instead.  Distinct from N2_CONFIRM_CHI2_MAX,
# which gates whether an n=2 *track* publishes at all — that stays unaffected;
# this only decides which velocity a solve that is already publishing shows.
CV_VEL_ADOPT_CHI2_MAX = float(os.getenv("CV_VEL_ADOPT_CHI2_MAX", "5.0"))

# Oldest ADS-B fix still usable as a coverage calibration point.  At 250 m/s a
# 10 s fix is 2.5 km stale, which is already coarse against a 5°/72-bin polar
# grid; beyond that the point stops describing where the target was when the
# node detected it.  The frame path used to apply no age gate at all and took
# whatever _fresh_adsb returned — up to 60 s, i.e. 15 km.  See
# services/calibration.py, which both recording sites now go through.
CAL_MAX_ADSB_AGE_S = 10.0

# Oldest last-detection stamp still allowed to characterize node coverage.
# Detection events arrive at the ~1 Hz frame cadence, so 5 s tolerates a
# couple of dropped frames while bounding a 250 m/s target to ~1.25 km past
# its last actual detection — the same staleness budget CAL_MAX_ADSB_AGE_S
# applies to the fix itself. The emit path stays alive DISPLAY_STALE_TRACK_S
# (15 s) past the last detection for display; calibration must not inherit
# that window, or the coverage polygon paints an aircraft's exit path as
# detected ground.  See services/track_gates.py.
CAL_DETECTION_FRESH_S = 5.0

# Tightest bound between a calibration point's ADS-B fix and the detection
# event it is supposed to describe.  A calibration point must describe where
# the target WAS WHEN THE NODE DETECTED IT — but CAL_DETECTION_FRESH_S and
# CAL_MAX_ADSB_AGE_S above are both gates measured against `now`, the moment
# the emit loop happens to run, not against each other.  So for up to
# CAL_DETECTION_FRESH_S after the last real detection, the emit loop kept
# recording the LIVE fix while the aircraft flew on: past the wedge edge at
# medium range, or — near the RX, where 1 km of travel is on the order of 60°
# of bearing — at an arbitrary bearing entirely.  Bounding
# |fix_ts - detection_ts| pins the recorded position to the detection event
# itself, independent of how fresh either one is relative to now: 2 s at
# 250 m/s is <= 0.5 km of skew, well inside the 5°-bin quantisation at the
# ranges where this matters.  See services/calibration.py, the one place
# that enforces it, and services/track_gates.py, which supplies both
# timestamps.
CAL_FIX_DETECTION_SKEW_S = 2.0

# ── Calibration from the CLAIM lane (KNOWN_LANE_MODE != off) ─────────────────
# Since KNOWN_LANE_MODE defaulted to "binding" (#240, 2026-08-25) the emit-loop
# path above records nothing for a synthetic node: claiming strips the bound
# detections from the frame before the tracker sees them, so
# track.last_detection_adsb_hex never gets set and every synthetic node's
# newest calibration point is dated 2026-08-25.  The claim lane is now the one
# source under that mode (services/known_claiming.py), under a rule much
# stricter than claiming itself.
#
# Residual bound for a claim that may characterize coverage, UNSCALED by fix
# age (unlike the claim gate itself).  The claim gate is 10 µs / 25 Hz, which
# is where it has to be to bind an echo at all; the simulator's measurement
# noise is sigma 0.1–0.2 µs of delay and 2–4 Hz of Doppler
# (retina_simulation.world.generate_detections_for_node), so 3 µs / 8 Hz is
# still >5 sigma at the noisy end while shrinking the delay × Doppler area a
# WRONG aircraft can land in by ~10x.  A claim is a bind; a calibration point
# is a claim this node would bet its coverage polygon on.
CAL_CLAIM_DELAY_US = 3.0
CAL_CLAIM_DOPPLER_HZ = 8.0

# Maturity bar, the counterpart of the emit path's ``n_detections >= 3``: a
# one-frame coincidence between a wrong hex's dead-reckoned fix and a clutter
# peak is exactly what a tight residual cannot rule out on its own, and it
# cannot repeat frame after frame at a consistent (delay, Doppler).  Three
# claims of the same hex by the same node, with no gap larger than
# CAL_CLAIM_STREAK_GAP_S between consecutive ones, is a LINK rather than a
# coincidence.  10 s: a node's frames arrive ~1 s apart and the simulator's
# SNR-dependent miss rate reaches 40% at the detection threshold, so 2–4 s
# gaps are routine — the same reasoning that puts KNOWN_HOLD_MAX_GAP_S at 8 s,
# loosened because breaking a streak only costs a sample, not a track.
CAL_CLAIM_MIN_CLAIMS = 3
CAL_CLAIM_STREAK_GAP_S = 10.0

# ── FOV disappearance detector (services/tasks/analytics_refresh.py, services/fov_detectability.py) ──
# A vanished aircraft counts against a node's learned FOV only where the node should
# still see it, and never beyond the learned range cut.  On: inside that cut, the node's
# measured Pd for the aircraft's class at that range and altitude must be at least 0.5
# on a bearing in view, and the range cut alone decides wherever the Pd can't be read.
# 0 keeps the range cut alone.  Read through the module attribute.
FOV_DISAPPEARANCE_PD = os.getenv("FOV_DISAPPEARANCE_PD", "1").strip().lower() not in ("0", "false", "no", "off")

# ── ADS-B seeding (ADSB_SEED_MODE) ────────────────────────────────────────────
# A track view exports its ADS-B tag only if one of the newest N history
# detections carries it.  A swapped track's newest detections go untagged
# while track.adsb_hex stays stale — see the identity-swap note in
# services/track_gates.py — so one untagged newest frame is a receiver
# hiccup (still export the tag), but N consecutive untagged is the swap
# signature (withhold it).
ADSB_VIEW_TAG_FRESH_N = 3

# ── Known-target claiming (KNOWN_LANE_MODE) ──────────────────────────────────
# How long a hex stays in state.known_claims after its last claim.  2x the
# 60 s the ADS-B cache itself ages at (feed_gc): once the cache entry is gone
# no new claim can form for the hex, but the trust path reads a hex's residual
# *trend* out of the registry, and pruning on the cache's own horizon would
# wipe that history mid-assessment on a brief feed dropout.
KNOWN_CLAIMS_STALE_S = 120.0

# How recent a claim must be to put its hex on the map as an `adsb_single_node`
# entry.  Far tighter than the registry's own retention above, which exists to
# keep a residual *trend* readable: this one answers "is that node detecting
# this aircraft right now", and a claim older than a few frames is not evidence
# of a live detection.  5 s matches CAL_DETECTION_FRESH_S (the same "a couple
# of dropped frames" budget at the ~1 Hz frame cadence) and the horizon the
# frontend fades a claimed arc over, so the arc and the icon vanish together
# instead of one outliving the other.
CLAIMED_DISPLAY_FRESH_S = 5.0

# Oldest ADS-B fix a claimed-ADS-B feed entry (`adsb_single_node`,
# `adsb_multi_node`) may still be drawn from, measured at the feed's `now`.
# The claim's freshness above says nothing about its FIX: path 2 binds against
# cached fixes up to KNOWN_CLAIM_MAX_FIX_AGE_S (45 s) old and carries the fix
# as reported, and a hold carries its original fix for as long as it holds, so
# a claim made a second ago can hand the feed a 45 s-old fix — which, aged a
# few more seconds to `now`, is the ~49 s-old frozen icon seen live on
# 2026-09-29 (a271b0).  So the fix age is what gates the icon.
# 10 s, i.e. CAL_MAX_ADSB_AGE_S: the age past which calibration stops treating
# a fix as a description of where the aircraft is.  It also sits clear of
# every live source's refresh period — node tags are stamped at frame time and
# the adsb.retina.fm poller runs every ADSB_FALLBACK_INTERVAL_S (5 s) — so a
# transponder that is still reporting never trips it; only a silent one does.
# Inside it the entry is dead-reckoned from the fix (straight line at the
# fix's gs/track): 10 s at 250 m/s is 2.5 km of extrapolation, and a
# standard-rate turn bends away from that line by well under 1 km, inside the
# map's own 2 km dead-reckoning icon budget (DR_ICON_HIDE_DISTANCE_M).
CLAIMED_DISPLAY_MAX_FIX_AGE_S = CAL_MAX_ADSB_AGE_S

# ── Default antenna parameters ───────────────────────────────────────────────
YAGI_BEAM_WIDTH_DEG = 42.0  # Half-power beamwidth (°) of the fleet Yagis
YAGI_MAX_RANGE_KM = 50.0  # Default Yagi max range (km)

# ── Single-node ambiguity arcs ───────────────────────────────────────────────
# Floor on the measured differential range (delay_us * C_KM_US) below which no
# ambiguity arc is emitted.  A near-zero differential means the delay ellipse
# collapses onto the TX–RX baseline, so the "arc" renders as a tiny sliver
# hugging the baseline — a misleading blob that conveys no positional
# information.  Staging arc-UX diagnosis (2026-08): 36 of 415 emitted arcs
# were such <5 km blob stubs, median differential 2.6 km, many traced to
# clutter returns.  3.0 km clears that measured stub population.  The track
# itself still emits below the floor (position only, no arc) — see the
# floor exemption in services/track_gates.py's track_entry.
ARC_MIN_DIFFERENTIAL_KM = 3.0

# Anomaly types an arc-only (no fresh ADS-B) track may carry.  A single-node
# delay measurement constrains almost nothing about behaviour, so most anomaly
# streams are meaningless noise there — only physically loud signals survive:
# supersonic Doppler and extreme acceleration.  Everything else (orbits,
# identity swaps, position mismatches) needs either ADS-B truth or a
# multi-node solve to mean anything.
ARC_ONLY_ANOMALY_ALLOWLIST = frozenset(
    {
        "supersonic",
        "instant_acceleration",
        "anomalous_acceleration",
    }
)

# ── Track & history limits ───────────────────────────────────────────────────
TRACK_HISTORY_MAX = 60  # Rolling position buffer per aircraft
GROUND_TRUTH_MAX = 120  # Ground truth trail length
ANOMALY_LOG_MAX = 500  # Max anomaly log entries

# ── Flush & refresh intervals (seconds) ──────────────────────────────────────
AIRCRAFT_FLUSH_INTERVAL_S = 1.0  # aircraft.json write + WS broadcast cadence (1 Hz)
ANALYTICS_REFRESH_INTERVAL_S = 30  # Background analytics recompute
# Detection archive batch write — one Parquet file per node per hour.
# At ~1 fps that's ~3600 frames/hour ≈ 300 KB zstd Parquet, which is the
# minimum size we want for analytics queries; smaller files (the previous
# 30 s cadence) create the small-files problem at scale.
ARCHIVE_FLUSH_INTERVAL_S = 3600
ARCHIVE_BATCH_MAX = 10000  # Safety cap; should not normally trigger
# How long a node's archive buffer may keep failing to write before it is
# abandoned — but only once the node itself has left connected_nodes.  Frames
# are deliberately retained across a failed write (disk full, permissions), and
# the buffer key is popped only on a *successful* write that empties it, so a
# node that departs mid-outage pinned its frames for the process lifetime and
# was retried on every flush cycle forever.  Six cycles at the hourly cadence
# above; a node that is still connected keeps its data indefinitely regardless.
ARCHIVE_BUFFER_FAIL_TTL_S = float(os.getenv("ARCHIVE_BUFFER_FAIL_TTL_S", "21600"))
TRACK_ARCHIVE_FLUSH_INTERVAL_S = 60  # Multi-node solver track archive flush cadence

# ── Public tracks archive reads (routes/tracks_archive.py) ───────────────────
TRACKS_WINDOW_MAX_MS = 60 * 60 * 1000  # /api/data/tracks: widest from..to window
TRACKS_ROW_CAP = 50_000  # /api/data/tracks: rows per answer; past it, truncated
TRACKS_AVAILABILITY_MAX_DAYS = 92  # /api/data/tracks/availability: widest range, days inclusive
# A row lands in the partition of the UTC day its batch was flushed, normally
# within a flush interval of its solve, so a window reads this far into the
# day after it. A batch held back longer across a midnight (a write retried
# after a disk failure) is missed by windows before that midnight.
TRACKS_PARTITION_SLACK_MS = 10 * 60 * 1000


def _parse_non_negative_int(name: str, raw: str | None, default: int) -> int:
    """``raw``, the value of ``name``, as a non-negative int, else ``default``.

    Unset or blank is the default; negative or not an integer is the default
    with a warning naming the variable.
    """
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        logging.warning("%s=%r is not an integer, using %d", name, raw, default)
        return default
    if value < 0:
        logging.warning("%s=%r is negative, using %d", name, raw, default)
        return default
    return value


# What services/tracks_store.py keeps in memory: decoded row groups, footer
# summaries and per-day hour counts, together. 0 caches nothing.
TRACKS_CACHE_MAX_BYTES = _parse_non_negative_int(
    "TRACKS_CACHE_MAX_BYTES", os.getenv("TRACKS_CACHE_MAX_BYTES"), 256 * 1024 * 1024
)

# ── Public archive read limit (services/archive_rate_limit.py) ──────────────
# Reads per client address across the map's archive routes, in two fixed
# windows that must both have room. backend/.env.example says what the map
# spends against them.
ARCHIVE_RATE_BURST_DEFAULT = 30  # per 10 s
ARCHIVE_RATE_PER_MINUTE_DEFAULT = 120  # per 60 s


def archive_rate_limits() -> tuple[int, int]:
    """(ARCHIVE_RATE_BURST, ARCHIVE_RATE_PER_MINUTE), read at call time.

    Each is a non-negative integer and 0 turns that window off; unset or blank
    it is the default, and negative or not an integer, the default with a
    warning. Not bound at import, for the reason force_retire_prefixes() gives
    below: main.py calls load_dotenv() after the route imports, so an
    import-time read would miss a limit set in backend/.env.
    """
    return (
        _parse_non_negative_int("ARCHIVE_RATE_BURST", os.getenv("ARCHIVE_RATE_BURST"), ARCHIVE_RATE_BURST_DEFAULT),
        _parse_non_negative_int(
            "ARCHIVE_RATE_PER_MINUTE", os.getenv("ARCHIVE_RATE_PER_MINUTE"), ARCHIVE_RATE_PER_MINUTE_DEFAULT
        ),
    )


# ── Public detections archive reads (routes/detections_archive.py) ──────────
DETECTIONS_WINDOW_MAX_MS = 10 * 60 * 1000  # /api/data/detections: widest from..to window
DETECTIONS_ROW_CAP = 100_000  # /api/data/detections: rows per answer; past it, truncated
# What a flush that started after a frame was taken may still miss of it: a
# node clock running behind the server's, and the flush cycle itself.
DETECTIONS_FLUSH_ALLOWANCE_MS = 10 * 60 * 1000
# A detection lands in the partition of the UTC day its node's buffer was
# flushed, up to a flush interval after the frame, so a window reads this far
# into the day after it: the interval plus the allowance above. A batch held
# back longer across a midnight (a write retried after a disk failure) is
# missed by windows before that midnight. It is also how long after a window
# ends the archive may still be writing it (/api/data/detections' pending).
DETECTIONS_PARTITION_SLACK_MS = ARCHIVE_FLUSH_INTERVAL_S * 1000 + DETECTIONS_FLUSH_ALLOWANCE_MS
# How far ahead of the server a node's clock may run: a flush writes frames
# taken before it, so a file whose name says it was flushed more than this
# before a window opened is not opened for it. Frames from a node running
# further ahead are missed by windows that open after their flush.
DETECTIONS_CLOCK_SKEW_MS = 10 * 60 * 1000

# ── Detection mirror (production forwards accepted v1 frames elsewhere) ──────
DETECTION_MIRROR_FLUSH_INTERVAL_S = 1.0  # One batched POST per second
# Ten flush intervals at the contract's ceiling (12 nodes at 2 Hz = 24 frames/s).
# Deliberately small: the mirror sheds rather than accumulating a backlog when
# the receiving environment is unreachable.
DETECTION_MIRROR_QUEUE_MAX = 240
DETECTION_MIRROR_TIMEOUT_S = 2.0  # Bounds a hung receiver
DETECTION_MIRROR_LOG_INTERVAL_S = 60.0  # Throttle for the drop/failure line

# ── Registry mirror (production pushes its node registry to the same receivers) ──
REGISTRY_MIRROR_INTERVAL_S = 60.0  # One diff per minute
REGISTRY_MIRROR_FULL_INTERVAL_S = 6 * 3600.0  # Full resync, which also restores prod's rows over local edits
REGISTRY_MIRROR_TIMEOUT_S = 20.0  # A first sync carries the whole registry
# Under nginx's default 1 MiB request cap with room to spare, so no location
# needs a cap of its own.
REGISTRY_MIRROR_CHUNK_BYTES = 512 * 1024

# ── ADS-B snapshot archive (services/tasks/adsb_snapshot.py, routes/adsb_archive.py) ──
# The server's ADS-B picture (node receivers, the simulator's own fleet, ADSBHub
# via adsb.retina.fm) is snapshotted every ADSB_SNAPSHOT_INTERVAL_S and written to
# coverage_data/adsb/ once per ADSB_SNAPSHOT_FLUSH_INTERVAL_S.  On unless set to 0.
ADSB_SNAPSHOT_ENABLED = os.getenv("ADSB_SNAPSHOT_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
ADSB_SNAPSHOT_INTERVAL_S = 10
ADSB_SNAPSHOT_FLUSH_INTERVAL_S = 60
# Snapshots held while raw-part writes keep failing (one hour of them); past it
# the oldest are dropped, so a failing disk costs bounded memory.
ADSB_SNAPSHOT_BUFFER_MAX = 360
ADSB_WINDOW_MAX_MS = TRACKS_WINDOW_MAX_MS  # /api/data/adsb: widest from..to window
ADSB_ROW_CAP = 100_000  # /api/data/adsb: rows per answer; past it, truncated
# A row lands in the partition of the UTC day its batch was flushed, normally
# within a flush interval of its snapshot, so a window reads this far into the
# day after it (the tracks store's slack).
ADSB_PARTITION_SLACK_MS = TRACKS_PARTITION_SLACK_MS

# ── Archive lifecycle (object store offload + local disk cleanup) ────────────
ARCHIVE_OFFLOAD_AGE_DAYS = 1  # Upload to the object store after this many days
# Must be > ARCHIVE_OFFLOAD_AGE_DAYS. Files land in the object store after
# 1 day, then local copies are deleted after 3 days (2-day retry window if
# the upload fails).
ARCHIVE_RETENTION_DAYS = 3  # Delete local copy 3 days after creation
ARCHIVE_LIFECYCLE_INTERVAL_S = 3600  # Run lifecycle check every hour

# ── Archive compaction and cold reads (services/compaction.py) ───────────────


def _parse_env_count(name: str, default: int) -> int:
    """The environment variable ``name`` as an int >= 0, else ``default``, warning when it is set but unusable."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        logging.warning("%s=%r is not an integer, using %d", name, raw, default)
        return default
    if value < 0:
        logging.warning("%s=%r is negative, using %d", name, raw, default)
        return default
    return value


# A tracks day partition is compacted this long after its UTC end, so a flush
# that began before midnight has landed in it.
TRACKS_COMPACT_SETTLE_MS = 30 * 60 * 1000
# Compacted tracks days kept on local disk; 0 keeps them forever.
TRACKS_COMPACT_RETENTION_DAYS = _parse_env_count("TRACKS_COMPACT_RETENTION_DAYS", 365)
# The bound of the local cache of compacted days fetched from object storage;
# 0 keeps nothing between requests.
TRACKS_COLD_CACHE_MAX_BYTES = _parse_env_count("TRACKS_COLD_CACHE_MAX_BYTES", 2 * 1024 * 1024 * 1024)
# Seconds "this tracks day has no compact in object storage" is remembered; 0 remembers nothing.
TRACKS_COLD_MISS_TTL_S = _parse_env_count("TRACKS_COLD_MISS_TTL_S", 600)

# The ADS-B snapshot store (ADS-B block above) is compacted and read back the
# same way, with knobs of its own. A day partition is compacted this long after
# its UTC end, so a flush that began before midnight has landed in it.
ADSB_COMPACT_SETTLE_MS = 30 * 60 * 1000
# Compacted ADS-B days kept on local disk; 0 keeps them forever.
ADSB_COMPACT_RETENTION_DAYS = _parse_env_count("ADSB_COMPACT_RETENTION_DAYS", 365)
# The bound of the local cache of compacted ADS-B days fetched from object
# storage; 0 keeps nothing between requests.
ADSB_COLD_CACHE_MAX_BYTES = _parse_env_count("ADSB_COLD_CACHE_MAX_BYTES", 1024 * 1024 * 1024)
# Seconds "this ADS-B day has no compact in object storage" is remembered; 0 remembers nothing.
ADSB_COLD_MISS_TTL_S = _parse_env_count("ADSB_COLD_MISS_TTL_S", 600)

# ── Aircraft type database (services/tasks/aircraft_db_refresh.py, services/aircraft_db.py) ──
# A child process downloads the Mictronics and FAA aircraft files and builds
# coverage_data/aircraft_db/aircraft_db.npz, ICAO hex to ICAO type, every
# AIRCRAFT_DB_REFRESH_INTERVAL_S.  On unless AIRCRAFT_DB_ENABLED is set to 0.
AIRCRAFT_DB_REFRESH_INTERVAL_S = 7 * 86400
AIRCRAFT_DB_RETRY_S = 6 * 3600  # After a failed run


class AircraftDbSettings(NamedTuple):
    enabled: bool
    mictronics_url: str
    faa_url: str
    # The registry's CDN answers 403 to anything but a browser string.
    faa_user_agent: str
    # Before the first fetch of a boot: the boot stays free of the child's load, a
    # crash loop doesn't re-download, and a `with TestClient(app)` lifespan ends long
    # before it, so the suite never reaches the sources.
    start_delay_s: int
    timeout_s: int  # The child is killed past this


def aircraft_db_settings() -> AircraftDbSettings:
    """The aircraft database's AIRCRAFT_DB_* settings, read at call time.

    Not bound at import, for the reason force_retire_prefixes() gives below: an
    import-time read would miss anything set in backend/.env.
    """
    return AircraftDbSettings(
        enabled=os.getenv("AIRCRAFT_DB_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off"),
        mictronics_url=os.getenv("AIRCRAFT_DB_MICTRONICS_URL")
        or "https://github.com/Mictronics/aircraft-database/raw/refs/heads/main/indexedDB_old.zip",
        faa_url=os.getenv("AIRCRAFT_DB_FAA_URL") or "https://registry.faa.gov/database/ReleasableAircraft.zip",
        faa_user_agent=os.getenv("AIRCRAFT_DB_FAA_USER_AGENT")
        or "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130.0 Safari/537.36",
        start_delay_s=_parse_env_count("AIRCRAFT_DB_START_DELAY_S", 600),
        timeout_s=_parse_env_count("AIRCRAFT_DB_TIMEOUT_S", 1800),
    )


# ── Node performance job (services/tasks/performance_refresh.py, services/performance_job.py) ──
# Once a day a child process reads yesterday's archive one node at a time, keeps a
# table of counts per node and day under coverage_data/performance/days/, and writes
# each node's coverage_data/performance_<id>.json from the trailing window.  On unless
# PERFORMANCE_JOB_ENABLED is set to 0.  The tower lookup that opens each run gets
# PERFORMANCE_JOB_TOWER_BUDGET_S of it, so the nodes keep the rest.
PERFORMANCE_WINDOW_DAYS = 7
PERFORMANCE_TABLES_KEPT_DAYS = 35
PERFORMANCE_REFIT_INTERVAL_DAYS = 30
PERFORMANCE_RETRY_S = 6 * 3600  # After a failed run
# Under coverage_data: the child writes it last, and the task reads when a run ended from it.
PERFORMANCE_LAST_RUN_FILE = "performance/last_run.json"
_PERFORMANCE_JOB_TIME_UTC = time(2, 30)


class PerformanceSettings(NamedTuple):
    enabled: bool
    # After the day's last archive flush and compaction's settle.
    time_utc: time
    timeout_s: int  # The child is killed past this
    tower_budget_s: int  # The tower lookup starts no request past this, so keep it under timeout_s
    # Before the first run of a boot, which then catches up on a slot it missed.
    start_delay_s: int
    tower_finder_url: str


def _performance_job_time() -> time:
    """PERFORMANCE_JOB_TIME_UTC (HH:MM), else the default, warning when it is set but unusable."""
    raw = os.getenv("PERFORMANCE_JOB_TIME_UTC")
    if raw is None or not raw.strip():
        return _PERFORMANCE_JOB_TIME_UTC
    try:
        return datetime.strptime(raw.strip(), "%H:%M").time()
    except ValueError:
        logging.warning("PERFORMANCE_JOB_TIME_UTC=%r is not HH:MM, using %s", raw, _PERFORMANCE_JOB_TIME_UTC)
        return _PERFORMANCE_JOB_TIME_UTC


def performance_settings() -> PerformanceSettings:
    """The node performance job's settings, read at call time, for the reason aircraft_db_settings() gives."""
    return PerformanceSettings(
        enabled=os.getenv("PERFORMANCE_JOB_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off"),
        time_utc=_performance_job_time(),
        timeout_s=_parse_env_count("PERFORMANCE_JOB_TIMEOUT_S", 1800),
        tower_budget_s=_parse_env_count("PERFORMANCE_JOB_TOWER_BUDGET_S", 900),
        start_delay_s=_parse_env_count("PERFORMANCE_JOB_START_DELAY_S", 600),
        tower_finder_url=os.getenv("TOWER_FINDER_URL") or "http://tower-finder-service:8000",
    )


# ── Solver performance weights (services/solver_weights.py) ──
# With this on, the solver weights each node's measurements by the performance figures
# in its coverage_data/performance_<id>.json; nodes without them keep the SNR weight.
# Off by default.  Read through the module attribute at call time.
SOLVER_PERFORMANCE_WEIGHTS = os.getenv("SOLVER_PERFORMANCE_WEIGHTS", "0").strip().lower() in ("1", "true", "yes", "on")


# ── Weekly archive feedback to tower-finder (services/tasks/tower_outcome_post.py, services/tower_outcome.py) ──
# Once a week, from Monday 04:00 UTC, each real public node's performance figures go
# to tower-finder's POST /api/feedback/tower-outcome as one archive row.  Nothing is
# sent, and no connection made, while TOWER_FINDER_FEEDBACK_TOKEN is unset or blank.
TOWER_OUTCOME_BATCH_SIZE = 100  # tower-finder's MAX_BATCH: a longer list is refused whole
TOWER_OUTCOME_RETRY_S = 3600  # After a failed run, and the longest sleep between checks
TOWER_OUTCOME_DUE_WEEKDAY = 0  # Monday, as datetime.weekday() counts
TOWER_OUTCOME_DUE_TIME_UTC = time(4, 0)  # After the daily performance run has written its files
TOWER_OUTCOME_TIMEOUT_S = 30.0  # Per request
# A file whose window ended longer ago than this before the post day is a node gone
# quiet, and its old figures are not sent again under a new week.
TOWER_OUTCOME_MAX_WINDOW_AGE_DAYS = 7
# Under coverage_data: the last ISO week posted, written once every batch was taken.
TOWER_OUTCOME_STATE_FILE = "tower_outcome_posted.json"


class TowerOutcomeSettings(NamedTuple):
    token: str  # Blank: the weekly post is off
    tower_finder_url: str


def tower_outcome_settings() -> TowerOutcomeSettings:
    """The weekly post's settings, read at call time, for the reason aircraft_db_settings() gives."""
    return TowerOutcomeSettings(
        token=os.getenv("TOWER_FINDER_FEEDBACK_TOKEN", "").strip(),
        tower_finder_url=os.getenv("TOWER_FINDER_URL") or "http://tower-finder-service:8000",
    )


# ── Tower match on the node's config row (services/tasks/tower_match_refresh.py) ──
# A background task asks tower-finder's lookup for each active node's configured
# tower and keeps the answer on the node's config row.
TOWER_MATCH_START_DELAY_S = 120  # After boot, so the first pass stays off the startup load
TOWER_MATCH_INTERVAL_S = 600  # Between passes
TOWER_MATCH_MAX_AGE_S = 7 * 86400  # A match older than this is asked for again


class TowerMatchSettings(NamedTuple):
    enabled: bool  # False: the task does nothing and makes no connection
    tower_finder_url: str


def tower_match_settings() -> TowerMatchSettings:
    """The tower match task's settings, read at call time, for the reason aircraft_db_settings() gives."""
    return TowerMatchSettings(
        enabled=os.getenv("TOWER_MATCH_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off"),
        tower_finder_url=os.getenv("TOWER_FINDER_URL") or "http://tower-finder-service:8000",
    )


# ── users.db backup to the object store ──────────────────────────────────────
# Daily snapshot via VACUUM INTO + upload to the object store under
# backups/users-db/.
# 30 days is the cheapest "sane" retention: enough to recover from a
# realised-too-late deletion (a node owner cleared by mistake typically
# surfaces within a week), short enough that the bucket doesn't grow
# unbounded as the user table itself does.
USERS_DB_BACKUP_INTERVAL_S = 86400  # Once per day
USERS_DB_BACKUP_RETENTION_DAYS = 30  # Keep last N daily snapshots in the object store

# ── Geolocation solver ───────────────────────────────────────────────────────
GEO_INTERVAL_S = 10.0  # Per-track solver rate limit (seconds)
PRUNE_INTERVAL_S = 60.0  # Stale-entry pruning interval (seconds)
STALE_TRACK_S = 120.0  # Remove tracks not updated in this window

# How long a track with no fresh detections keeps appearing in aircraft.json.
# Distinct from STALE_TRACK_S, which controls when the tracker *forgets* the
# track entirely.  Single-node detections are intermittent, so dropping a track
# the instant detections pause makes aircraft flicker; but STALE_TRACK_S=120 s
# meant a stationary icon was painted for two minutes while the real aircraft
# flew ~17 km away.  Within this window the position is dead-reckoned from the
# track's own velocity so it keeps pace instead of freezing; past it the entry
# stops rendering while the tracker keeps its state for re-acquisition.
DISPLAY_STALE_TRACK_S = 15.0

# Maximum time the arc speed/RMS gates may hold a track at its last emitted
# position.  The gates exist to absorb a single mis-associated frame; without a
# bound they latch (the reverted position becomes the next frame's reference)
# and freeze the icon indefinitely.  ~3-5 frames: long enough for the intended
# job, short enough to cap the resulting error at speed x 10 s (~1.5 km).
GATE_MAX_HOLD_S = 10.0

# How long a ground-truth trail keeps being served after its last push.
# The simulation orchestrator pushes ground truth every 2 s, so a live
# aircraft's trail tip is never more than ~4 s old.  This was previously
# folded into a shared 300 s constant, which meant an aircraft that despawned
# (lifetime expiry in world.step) stayed on the map as a stationary blue dot
# for five minutes — measured at 3 of 16 dots being such ghosts, with trail
# tips 243-284 s old and exactly 0.00 km of movement.  10 s is five push
# intervals: tolerant of a dropped push or two, without the ghosting.
# Same reasoning as DISPLAY_STALE_TRACK_S, which fixes this for radar tracks.
GT_DISPLAY_STALE_S = 10.0

# How long render trails (track_histories) survive without updates.  Longer on
# purpose: these draw the path *behind* an aircraft, so a generous tail is the
# desired behaviour rather than a staleness bug.
TRAIL_STALE_S = 300.0

# ── Target classification (drone detection) ──────────────────────────────────
DRONE_ALTITUDE_BOUNDS = [0, 500]  # metres ASL
DRONE_VELOCITY_BOUNDS = [-60, 60]  # m/s per component
DRONE_INITIAL_ALT_M = 80  # Solver initial guess altitude (m)
DRONE_MAX_SPEED_MS = 60.0  # Drone classification speed threshold (m/s)
DRONE_MAX_ALT_M = 600.0  # Drone classification altitude threshold (m)

# ── Frame processor cadences ─────────────────────────────────────────────────
ARC_REFRESH_S = 1.0  # Detection arc recompute cadence (s) — keep
# short so a deleted track's arc stops
# being broadcast quickly; otherwise the
# cached entry lingers up to this many
# seconds after the underlying detection
# ends, producing visible ghost arcs.
GT_REFRESH_S = 5.0  # Ground-truth snapshot refresh cadence (s)

# ── Periodic task intervals ──────────────────────────────────────────────────
REPUTATION_INTERVAL_S = 60  # Reputation evaluator sleep (s)
# The server clock behind node availability: the minutes this process could
# take frames.  Ticked well inside a minute so none is missed.  It starts only
# after a grace, as nodes take a while to reconnect after a restart and those
# minutes are the server's, not theirs.
SERVER_CLOCK_TICK_S = 20
SERVER_CLOCK_GRACE_S = 300
ADSB_TRUTH_INTERVAL_S = 120  # ADS-B truth fetcher sleep (s)
ADSB_BACKOFF_S = 300  # Rate-limit backoff (s)
# adsb-service poll for claim candidates (services/tasks/adsb_fallback.py): every
# region once per cycle.  A fix waits on average half this long before a frame
# claims against it, and calibration refuses one older than CAL_MAX_ADSB_AGE_S.
ADSB_FALLBACK_INTERVAL_S = 5.0
# One process-wide budget for adsb-service requests (services/adsb_budget.py).
# The droplet allows 2 requests a second, burst 10, per address, and the fleet's
# own client shares that address.  The fallback poller peaks at 8 requests per
# 5 s cycle (1.6 a second), and 2.0 minus the fleet's 0.2 leaves 1.8, so the
# bucket refills 1.7 a second and holds 6, which sits under the limit.
# The poller keeps its pace and queues for a token as before.  The aircraft
# lookups draw only on what the bucket holds above ADSB_BUDGET_SKY_RESERVE
# tokens, and never queue, so under a poller busy with many regions the sky is
# refused and answers stale or unavailable.
# A poller caller whose token is more than MAX_WAIT_S away is refused rather
# than held, and a 429 closes the gate for its Retry-After, capped at
# PENALTY_MAX_S.
ADSB_BUDGET_RATE_PER_S = 1.7
ADSB_BUDGET_BURST = 6
ADSB_BUDGET_MAX_WAIT_S = 2.0
ADSB_BUDGET_PENALTY_MAX_S = 60.0
ADSB_BUDGET_SKY_RESERVE = 3
# How much newer an adsb-service fix must be than a node's own for the same hex
# before claiming takes it instead.  Past this the node's fix can never pass
# calibration's age limit where the fallback's still can; inside it the node's
# own evidence is kept.
ADSB_NODE_FIX_PRECEDENCE_S = CAL_MAX_ADSB_AGE_S


_warned_bounded_env: set[str] = set()


def parse_bounded_float_env(name: str, default: float, low: float, high: float) -> float:
    """The environment variable ``name`` as a number in [low, high], else ``default``.

    A set but unusable value (not a number, NaN, infinite, out of range) warns by
    name and range only: the value itself is never quoted.  It warns once per
    name, as callers read it on every request.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not low <= value <= high:  # False for NaN too
        if name not in _warned_bounded_env:
            _warned_bounded_env.add(name)
            logging.warning("%s must be a number from %g to %g, using %g", name, low, high, default)
        return default
    return value


# ── Aircraft above a point's horizon (services/sky_aircraft.py) ──────────────
# Answered from a per-cell cache refreshed on demand: a cell is fetched at most
# every REFRESH_S however many users ask, a fetch that fails serves the last
# answer up to STALE_MAX_S, and at most SKY_MAX_CELLS cells are held.  The
# SKY_AIRCRAFT_RANGE_KM, _REFRESH_S and _STALE_MAX_S settings are read when a
# request comes in (services/sky_aircraft.py), not here: main.py loads
# backend/.env after this module is imported.
SKY_MAX_CELLS = 128
# A signed-in account can post any place, and every cell not yet cached costs
# one upstream request.  This caps how fast cells enter the cache, for all
# accounts together; a few accounts asking for many new places can delay other
# users' first request in a new place.  A cold cell over the cap is answered
# unavailable and not cached, and a cached cell is not affected.
SKY_COLD_CELL_RATE_PER_S = 0.5
SKY_COLD_CELL_BURST = 3
# httpx's timeouts are per read, so a body that trickles never times out; this
# bounds the whole fetch of one cell.
SKY_FETCH_DEADLINE_S = 10.0

# ── Satellites for the app's sky view (services/sky_satellites.py) ───────────
# One CelesTrak query, kept in the provider_snapshots table so the schedule
# holds across restarts and processes.  CelesTrak updates GP data once every
# 2 hours and refuses a second download of the same query inside that window
# with a 403 (https://celestrak.org/usage-policy.php), so a fetch is due
# REFRESH_S after the last one, a minute past the window.
SKY_SATELLITES_REFRESH_S = 2 * 3600 + 60
# After a 403, 404, 301 or any other answer that is not a 200 and not a 5xx: a
# second error inside the window counts towards the 50 that get the server
# firewalled, so no attempt for a whole window.
SKY_SATELLITES_REFUSED_RETRY_S = 2 * 3600
# After a 5xx, a timeout or a network error: "All requests should stop for at
# least 15 minutes".  It is also the fetch lease: a process that dies mid-fetch
# leaves an outcome nobody knows, which is waited out as a timeout is.
SKY_SATELLITES_FAILED_RETRY_S = 15 * 60
SKY_SATELLITES_LEASE_S = SKY_SATELLITES_FAILED_RETRY_S
# How long a request waits for this process's fetch when it has no copy it may serve:
# nothing stored, or the stored one older than SKY_SATELLITES_UNAVAILABLE_S.  The app
# gives up on a request after 10 s, so the answer has to leave before that; a slower
# fetch still lands in the store for the next request.
SKY_SATELLITES_FIRST_WAIT_S = 8.0
# A stored copy older than STALE_S is served marked stale, and one older than
# UNAVAILABLE_S is not served at all.
SKY_SATELLITES_STALE_S = 4 * 3600
SKY_SATELLITES_UNAVAILABLE_S = 7 * 24 * 3600

# ── Weather balloons for the app's sky view (services/sky_balloons.py) ───────
# An in-memory mirror of SondeHub's live MQTT feed (clients/sondehub.py), opened
# by an app request and closed when nobody asks.  SondeHub: "Do not regularly
# poll these APIs! ... We have a Websockets MQTT feed which is the recommended
# way of accessing 'live' data", and "Rather than having each client connect to
# SondeHub directly consider running a proxy/mirror of the data for your users".
# The feed closes once nobody has asked for this long: no upstream traffic while nobody asks.
SKY_BALLOONS_IDLE_S = 600
# A request waits for a new connection's first batch until that connection is this old,
# inside the 10 s the app gives a request.
SKY_BALLOONS_FIRST_WAIT_S = 8.0
# A sonde whose last frame is older than this is no longer live: not served, and pruned.
SKY_BALLOONS_LIVE_S = 30 * 60
# Frames carry GPS time, which runs a few seconds ahead; one further ahead than this is refused.
SKY_BALLOONS_FUTURE_S = 300
# A new connection's answers, and those of a feed that resumes after SKY_BALLOONS_LIVE_S of silence, are marked stale until it has been receiving for this long.
SKY_BALLOONS_WARM_S = 60
# Answers are marked stale when no batch has arrived for this long (the feed carries ~58 a second).
SKY_BALLOONS_SILENT_S = 60
# After a failed connection none is opened for RETRY_MIN_S, doubling per failure up to RETRY_MAX_S.
SKY_BALLOONS_RETRY_MIN_S = 30
SKY_BALLOONS_RETRY_MAX_S = 600
# A connection that lived this long counts as healthy: its failure starts the backoff over.
SKY_BALLOONS_HEALTHY_S = 300
# At most this many sondes are held (about 190 fly at once near a launch peak); new ones beyond are refused.
SKY_BALLOONS_MAX_SONDES = 5000
# At most this many balloons in one answer, the nearest ones.
SKY_BALLOONS_MAX_ANSWER = 50
# The websocket lookup, the websocket handshake and each MQTT handshake step end by then.
SONDEHUB_FETCH_DEADLINE_S = 10.0
# MQTT keepalive announced in CONNECT: a ping goes out every half of it, and a
# connection that hears nothing for one and a half of it is dead.
SONDEHUB_MQTT_KEEPALIVE_S = 60
# The largest websocket message or MQTT packet taken (a batch averages 7.5 KB).
SONDEHUB_MAX_MESSAGE_BYTES = 4 * 1024 * 1024

# ── Rocket launches for the app's sky view (services/sky_launches.py) ───────
# Launch Library 2 (https://thespacedevs.com/llapi): "You can make 15 requests an
# hour without a key."  One fetch at most every REFRESH_S after a 200 keeps this
# server to 4 an hour, and the schedule is stored, so restarts add none.
SKY_LAUNCHES_REFRESH_S = 15 * 60
# After a 5xx, a timeout, a network error, a 200 that is not a readable launch list (not the
# LL2 shape, or every result dropped) or any other answer that is not a 200 (a 429 aside):
# no retry before 15 minutes, and the stored copy is kept.
SKY_LAUNCHES_FAILED_RETRY_S = 15 * 60
# After a 429: the wait its Retry-After asks for, never less than SKY_LAUNCHES_FAILED_RETRY_S,
# and never more than a day, so a broken header cannot switch launches off for good.
SKY_LAUNCHES_RETRY_AFTER_CAP_S = 24 * 3600
# The fetch lease: a process that dies mid-fetch leaves an outcome nobody knows,
# which is waited out as a failure is.
SKY_LAUNCHES_LEASE_S = 15 * 60
# How long a request waits for this process's fetch when it has no copy it may serve:
# nothing stored, or the stored one older than SKY_LAUNCHES_UNAVAILABLE_S.  Inside the
# 10 s the app gives a request.
SKY_LAUNCHES_FIRST_WAIT_S = 8.0
# A stored copy older than SKY_LAUNCHES_STALE_S is served marked stale. One older than
# SKY_LAUNCHES_UNAVAILABLE_S is not served at all: launch times slip, and a day-old list
# would show launches that moved.
SKY_LAUNCHES_STALE_S = 3600
SKY_LAUNCHES_UNAVAILABLE_S = 24 * 3600
# The answer holds the launches whose NET falls between SKY_LAUNCHES_WINDOW_BEFORE_S ago and
# SKY_LAUNCHES_WINDOW_AFTER_S ahead, ends included: one that just went is still in the sky.
SKY_LAUNCHES_WINDOW_BEFORE_S = 3600
SKY_LAUNCHES_WINDOW_AFTER_S = 7 * 24 * 3600

# ── Node reputation penalties ────────────────────────────────────────────────
# Multiplier applied to EVERY reputation penalty in retina-analytics
# (NodeReputation.penalty_scale): trust 0.15/0.05 per evaluator pass, stale
# heartbeat 0.1, high detection rate 0.05, neighbour inconsistency 0.08, and
# the ADS-B cross-validation 0.1 charged from services/tasks/periodic.py.
# Rewards are untouched.
#
#   0  — no penalty is ever recorded, so no node can be blocked by any of
#        these paths (a penalty of 0 is dropped entirely: no ledger entry, no
#        reputation change).
#   1  — the historical behaviour.
#
# The default is 0, and that is a TEMPORARY stance taken 2026-09-18, not a
# decision that reputation should never bite.  The only trust input today is a
# single claim residual from the identity-first lane, and one out-of-threshold
# residual scores a node 0.0: the evaluator then charges 0.15 every
# REPUTATION_INTERVAL_S (60 s) pass, so 1.0 crosses the 0.2 block threshold in
# six minutes.  That is exactly what happened to a real mirrored node
# (node_ref ndebvzgeoij5t2l) on the test droplet from ONE sample — once
# blocked, record_detection_frame drops every frame it sends, apply_reward is
# a no-op, and the block is persisted by services/state_snapshot.py, so it
# survives restarts.  Restore penalties (scale 1) once trust is computed from
# enough evidence to be worth acting on; the evaluator's own min-sample bar
# lives in retina_analytics.trust.TRUST_MIN_SAMPLES.
#
# Blocks already recorded in a snapshot are NOT cleared by this switch — it
# only stops new penalties.  Use backend/scripts/unblock_nodes.py for those.


def _parse_penalty_scale(raw: str | None) -> float:
    """REPUTATION_PENALTY_SCALE as a non-negative finite float, else 0.

    A malformed or negative value must not silently become "penalties on":
    the safe reading of an unparseable gate here is the deployed default.
    """
    if raw is None or not raw.strip():
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logging.warning("REPUTATION_PENALTY_SCALE=%r is not a number — using 0 (no penalties)", raw)
        return 0.0
    if not math.isfinite(value) or value < 0:
        logging.warning("REPUTATION_PENALTY_SCALE=%r is not finite and >= 0 — using 0 (no penalties)", raw)
        return 0.0
    return value


REPUTATION_PENALTY_SCALE = _parse_penalty_scale(os.getenv("REPUTATION_PENALTY_SCALE"))

# ── External ADS-B query regions ─────────────────────────────────────────────
ADSB_CELL_SPACING_KM = 400.0  # Lattice cell size for grouping nodes into queries
# Padding every query region carries around its members, sized against the
# fleet's configured max_range_km (140 at the widest).  An assumption about the
# fleet, not a bound from the contract: node_config accepts max_range_km up to
# 1000, and a node configured past this margin detects aircraft the query never
# asks for, so the truth fetcher logs the shortfall rather than under-covering
# it silently.  Raising this raises every box's area and so its OpenSky credits.
ADSB_NODE_RANGE_MARGIN_KM = 150.0
# A query must reach a node anywhere in its cell plus that node's detection
# range, so radius >= spacing/sqrt(2) + margin = 283 + 150 = 433 km = 234 nm.
# That is the ceiling; real groups are tighter because geometry comes from the
# members, not the cell.  Stays under adsb.lol's 250 nm schema cap.
ADSB_MAX_REGIONS_PER_CYCLE = 8  # adsb.lol's measured burst bucket

# How old either side of an ADS-B cross-validation may be.  Applied to the
# external entry and to the node's sample separately, so the worst skew between
# them is twice this: at 250 m/s that is 7.5 km of honest motion against a
# 10 km mismatch bar, which leaves the bar measuring disagreement rather than
# elapsed time.  Tight enough that the check only fires on samples captured near
# a poll — widening it means dead-reckoning the entry first, not a bigger number.
XVAL_MAX_AGE_S = 15.0
# How far behind us a node's frame timestamp may sit and still be believed.
# Backlog makes a frame genuinely older than its arrival, and reporting that is
# the point, so this is wide enough not to mistake backlog for a broken clock.
ADSB_CAPTURE_MAX_SKEW_S = 300.0
# How far ahead of us it may sit.  Tight, and deliberately not symmetric with
# the above: a stamp in the future is not stale to any gate and never becomes
# so, so only network and scheduling jitter is allowed for.
ADSB_CAPTURE_MAX_LEAD_S = 2.0
# How long an external ADS-B entry stays servable after its own capture time.
# Derived, not chosen: a rate-limited poll cycle is already
# ADSB_TRUTH_INTERVAL_S + ADSB_BACKOFF_S apart, so anything tighter would blank
# the fallback during ordinary backoff.  The margin covers fetch latency.  This
# is an upper bound on how long an outage can go on serving last-good data, not
# a freshness claim: entries carry their true age and every consumer gates on it.
EXTERNAL_ADSB_MAX_AGE_S = ADSB_TRUTH_INTERVAL_S + ADSB_BACKOFF_S + 180
# Oldest external entry a consumer scoring solves will treat as truth.  Much
# tighter than the retention bound above, which only says when the poller stops
# holding an entry at all: at 250 m/s a 120 s fix is 30 km from the aircraft,
# and verification reports the difference as node error.
EXTERNAL_TRUTH_MAX_AGE_S = 120.0

# ── Admin / ops ──────────────────────────────────────────────────────────────
EVENT_LOG_MAX = 2000  # Event log buffer capacity
# The cadence the v1 contract sets for /v1/nodes/heartbeat, which the TCP client
# also beats on (s).
NODE_HEARTBEAT_INTERVAL_S = 60.0
NODE_OFFLINE_THRESHOLD_S = 120  # Heartbeat timeout → offline (s)
# A node heard from that files fewer than one frame a minute across the
# starvation window, capped at this many, is starved: 15 over the default 15
# minutes. A working node files one or two a second, and a node that cannot
# reach its radar still slips out the odd frame, so zero is the wrong line.
FRAME_STARVATION_MIN_FRAMES = 15
NODE_HEALTH_CHECK_INTERVAL_S = 30  # How often to check node liveness (s)
STORAGE_CACHE_TTL_S = 300.0  # Archive storage stats cache TTL (s)
CONFIG_LIVE_CACHE_TTL_S = 60.0  # Live node/tower config cache TTL (s)
INFRASTRUCTURE_CACHE_TTL_S = 60.0  # Admin Infrastructure page: DigitalOcean snapshot cache TTL (s)
INFRASTRUCTURE_BUILD_TIMEOUT_S = 8.0  # Deadline on one snapshot build (s), under the dashboard's 10 s abort

# ── Chain of custody limits ──────────────────────────────────────────────────
CHAIN_ENTRIES_MAX_PER_NODE = 500  # Max chain entries per node (rolling)
# A custody batch is canonical ASCII JSON, so inside a JSON string only `"` and
# `\` grow (to 2 bytes); the 64 KiB covers the entry and the envelope.
# Provisional until a 15-minute batch is measured on the test droplet.
CUSTODY_BATCH_MAX_CHARS = 4 * 1024 * 1024
CUSTODY_CHAIN_ENTRY_MAX_BODY_BYTES = 2 * CUSTODY_BATCH_MAX_CHARS + 64 * 1024  # 8256 KiB
IQ_COMMITMENTS_MAX_PER_NODE = 200  # Max IQ commitments per node (rolling)
RATE_BUCKETS_MAX_IPS = 10_000  # Max unique IPs in rate limiter

# ── Node retirement ──────────────────────────────────────────────────────────
# Which node ids the admin route will force-retire.  Empty, the default,
# imposes no restriction, which is what production wants: a decommissioned
# receiver stays in connected_nodes until something retires it, so retiring a
# real node needs force=true too, and a prefix test would refuse the operator
# case the endpoint exists for.  Staging sets the E2E suite's prefixes, because
# a mistaken sweep would cost something there.
#
# The same list names those ids disposable: the server retires them itself once
# quiet (services.node_retirement.retire_disposable_nodes), and unset it retires
# nothing.  It must never match a node that comes back, such as a fleet's
# synth- ids, or that node loses its coverage whenever it is away.
DISPOSABLE_SWEEP_INTERVAL_S = 600

# ── Emailed links ────────────────────────────────────────────────────────────
# How often expired sign-in, claim and address-change links are deleted
# (services/tasks/link_sweep.py).  A link lives 15 minutes
# (core.auth.MAGIC_LINK_EXPIRY_S), so its row is gone within 25 minutes.
LINK_SWEEP_INTERVAL_S = 600


def force_retire_prefixes() -> tuple[str, ...]:
    """Node id prefixes that may be force-retired, read at call time.

    Not bound at import: main.py calls load_dotenv() only after the route
    imports, so an import-time read misses anything set in backend/.env and
    the guard would resolve to unrestricted without saying so.  Retirement is
    rare, so re-reading costs nothing.
    """
    return parse_comma_list(os.getenv("NODE_FORCE_RETIRE_PREFIXES", ""))


# ── Public location fuzzing (node privacy) ───────────────────────────────────
# A receiver sits at someone's home.  Everything below is about what an
# UNAUTHENTICATED client is told, and nothing else: services/public_location.py
# applies a deterministic per-node offset at the serialization boundary, while
# the pipeline (node_pipeline → solver → association) keeps using the true
# coordinates.  Fuzzing anything the physics reads would move the aircraft, not
# the operator.  TX sites are licensed broadcast towers, public by definition,
# and are never fuzzed — fuzzing them would only hide which tower a node uses
# while leaving the tower itself on every map.
#
# The offset is a "donut": a bearing uniform in [0, 360) and a displacement
# uniform in [NODE_FUZZ_MIN_KM, NODE_FUZZ_MAX_KM].  The minimum is what makes
# it a donut rather than a disc — a uniform disc puts a meaningful share of
# nodes within a few hundred metres of home, which is the case the fuzz exists
# to prevent.
#
# The bounds are also part of the HMAC message public_location.py hashes, so
# editing either one re-draws each node's bearing as well as its distance.
# Changing them is therefore a re-fuzz of the whole fleet — see that module's
# docstring for why anything less would hand the true receiver back to anyone
# holding a published position from both frames.
#
# These are read at call time, not bound at import, for the same reason as
# force_retire_prefixes() above: main.py calls load_dotenv() after the route
# imports, so an import-time read would silently miss a salt set in
# backend/.env and every node would move the day the file started being read.
NODE_FUZZ_MODE_DEFAULT = "on"  # "off" disables; anything else enables
# Narrowed from [1.0, 3.0] on 2026-09-05.  The wider donut put a node in the
# wrong part of the metro area, which read on the map as a receiver that could
# not be where its own coverage said it was, and drew a 3 km uncertainty disc
# over most of a city at the zooms people actually use.  0.5 km is still a
# floor of several hundred houses, and the honest limit of what a single fuzzed
# anchor buys is set by correlation across channels, not by this radius —
# services/public_location.py says so at length.
NODE_FUZZ_MIN_KM_DEFAULT = 0.5  # Inner radius of the donut (km)
NODE_FUZZ_MAX_KM_DEFAULT = 1.0  # Outer radius of the donut (km)


def node_fuzz_mode() -> str:
    """Whether public payloads carry fuzzed coords: "on" (default) or "off"."""
    return (os.getenv("NODE_FUZZ_MODE") or NODE_FUZZ_MODE_DEFAULT).strip().lower()


def node_fuzz_min_km() -> float:
    """Minimum public-location displacement (km); falls back on a bad value."""
    try:
        return float(os.getenv("NODE_FUZZ_MIN_KM") or NODE_FUZZ_MIN_KM_DEFAULT)
    except ValueError:
        return NODE_FUZZ_MIN_KM_DEFAULT


def node_fuzz_max_km() -> float:
    """Maximum public-location displacement (km); falls back on a bad value.

    Also what ``location_uncertainty_km`` reports to clients, so a deployment
    that widens the donut widens the honest uncertainty disc with it.
    """
    try:
        value = float(os.getenv("NODE_FUZZ_MAX_KM") or NODE_FUZZ_MAX_KM_DEFAULT)
    except ValueError:
        return NODE_FUZZ_MAX_KM_DEFAULT
    # A max below the min would invert the interval and silently produce
    # displacements outside both bounds.  Clamp rather than raise: a
    # misconfigured pair must not stop the server serving.
    return max(value, node_fuzz_min_km())


# A receiver within this distance of another one of the same verified owner is at
# the same site: it is published from that one's position with that one's offset
# (services/node_sites.py, which explains the rules and why a point then stays
# where it is).  Two receivers on one roof are routinely two
# independently typed fixes tens of metres apart — the fleet has a 56 m and a
# 16 m case — and published separately they are two samples of one address.
# 150 m is comfortably wider than that scatter and far narrower than the gap
# between two operators' houses.  It is also well under NODE_FUZZ_MIN_KM, so
# the snap never brings a published point nearer the truth than the donut
# floor.  0 disables the proximity rule and leaves exact equality alone.
# A change counts for receivers placed or claimed after it, and moves nobody.
# Pairs up to twice this distance at different sites are logged.
NODE_FUZZ_SITE_KM_DEFAULT = 0.15


def node_fuzz_site_km() -> float:
    """Radius within which receivers of one verified owner are one receive site (km).

    Also read from NODE_FUZZ_SITE_AUDIT_KM, the variable's name while the
    distance only drove a log line, so a deployment that tuned it keeps its
    value.
    """
    raw = os.getenv("NODE_FUZZ_SITE_KM") or os.getenv("NODE_FUZZ_SITE_AUDIT_KM")
    try:
        return max(0.0, float(raw)) if raw else NODE_FUZZ_SITE_KM_DEFAULT
    except ValueError:
        return NODE_FUZZ_SITE_KM_DEFAULT


def node_fuzz_salt() -> str:
    """HMAC salt from the environment, or "" when the deployment sets none.

    An empty return means services/public_location.py falls back to the salt
    it persists under the runtime data dir, so offsets survive a restart
    without anyone having to configure anything.
    """
    return (os.getenv("NODE_FUZZ_SALT") or "").strip()
