"""What the server's own ADS-B says about a node on probation, for the administrator who decides.

A node on probation feeds nothing shared, so nothing checks what it sends. Here
each of its frames is compared with the ADS-B traffic it should hear
(services/shadow_claiming.py), and the counts are kept per epoch and UTC day in
`probation_evidence`. Nothing else is written and nobody else reads them:
no claim, no counter, no public figure, and nothing graduates on its own.

A look is one aircraft in one 10 s bucket of the node's own frame time in which
the node should have heard it, counted once however many frames the bucket has,
none of which need hold a detection. It is matched when some frame of the
bucket gives the aircraft a detection, and its error is that of the first one:
the best of twenty frames would make clutter look accurate. The decoy is counted
by the same rules, so its matches are what coincidence alone gives.

`observe` runs on the frame workers' threads, one frame of a node at a time, and
the flush on the event loop. Counts gather in memory as increments and are added
to the stored rows every EVIDENCE_FLUSH_INTERVAL_S, so a restart loses at most
the last minute and needs nothing read back.
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import numpy as np
from sqlalchemy import delete, exists, literal, or_, select, tuple_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

import core.users
from core import state
from core.nodes import Desktop, Node, PolledRadar, ProbationEvidence
from services import probation, shadow_claiming
from services.cancel_shield import to_completion
from services.shadow_claiming import WIDE_BIN_US, WIDE_WINDOW_US, Error, Look

logger = logging.getLogger(__name__)

EVIDENCE_FLUSH_INTERVAL_S = 60
# A node that has sent nothing for this long leaves memory.
IDLE_S = 2 * EVIDENCE_FLUSH_INTERVAL_S
# How long the days of an epoch the node has left are kept.
KEEP_LEFT_DAYS = 90
# The performance figures' bucket (services/performance_data.py).
BUCKET_MS = 10_000
# Per node and day. The counts go on without the aircraft past it.
MAX_AIRCRAFT = 1000

# Error histograms reach the gates at their widest, twice the fresh ones.
DELAY_LIMIT_US = 20.0
DELAY_BIN_US = 1.0
DOPPLER_LIMIT_HZ = 50.0
DOPPLER_BIN_HZ = 5.0

# ── An aircraft, over the days read ──────────────────────────────────────────
# A listing adds up every day's numbers, but the aircraft of the newest days only.
AIRCRAFT_DAYS = 7
# Expected once the node should have heard it for a minute in all, and matched
# when it was in at least half of its looks: a real echo comes and goes.
EXPECTED_LOOKS = 6
MATCHED_SHARE = 0.5

# ── The verdict on the declared position ─────────────────────────────────────
# Read from the wide window, set on recorded days of this fleet's radars, rightly
# and wrongly declared, moved by 5 km, and with their detections shifted in time.
# Fewer looks, or fewer aircraft, are one flight path rather than a sky.
MIN_LOOKS = 500
MIN_AIRCRAFT = 10
# Detections "beside" a prediction, wide enough for the 1 us median error and
# 0.9 us deviation of a rightly placed radar.
BESIDE_US = 2.0
# "Around" it: from clear of those out to where a receiver 5 km off puts an echo.
AROUND_US = (3.0, 33.0)
# How sure an excess over the decoy has to be. The place of the peak is searched
# for over the whole window, so the usual three would find one in noise.
SURE_SIGMA = 5.0
# How sure one excess has to be to count as larger than the other.
LARGER_SIGMA = 3.0
# An excess under this share of its background is traffic's own pattern (up to
# 2.5% when nothing matched), which enough looks would make look sure.
MIN_EXCESS = 0.05
# The most that may lie around, against beside, and still be one sharp peak: up
# to 0.4 where the position is right, from 1.1 with the receiver 5 km off.
SHARP_SHARE = 0.75
# A sharp peak this close to zero is the declared position, one past the second
# figure is another, and between the two the verdict stays open.
FITS_US = 2.0
OFF_US = 3.0
# With this many looks, and echoes beside fewer than this share of them, the node
# does not hear these aircraft: the weakest rightly placed radar has 3%.
MANY_LOOKS = 10_000
UNHEARD_SHARE = 0.01

_COUNTS = (
    "frames",
    "detections",
    "minutes_online",
    "looks",
    "matches",
    "chance_matches",
    "delay_error_sum",
    "delay_error_sq_sum",
    "doppler_error_sum",
    "doppler_error_sq_sum",
)
_HISTOGRAMS = ("delay_histogram", "doppler_histogram", "wide_delay_histogram")


def _bins(limit: float, width: float) -> list[list[int]]:
    """Two empty rows of bins from -limit to limit: the aircraft's own, then its decoy's."""
    return [[0] * round(2 * limit / width) for _ in range(2)]


@dataclass(slots=True)
class _Tally:
    """Counts to add to one row, under its column names."""

    frames: int = 0
    detections: int = 0
    minutes_online: int = 0
    looks: int = 0
    matches: int = 0
    chance_matches: int = 0
    delay_error_sum: float = 0.0
    delay_error_sq_sum: float = 0.0
    doppler_error_sum: float = 0.0
    doppler_error_sq_sum: float = 0.0
    delay_histogram: list[list[int]] = field(default_factory=lambda: _bins(DELAY_LIMIT_US, DELAY_BIN_US))
    doppler_histogram: list[list[int]] = field(default_factory=lambda: _bins(DOPPLER_LIMIT_HZ, DOPPLER_BIN_HZ))
    wide_delay_histogram: list[list[int]] = field(default_factory=lambda: _bins(WIDE_WINDOW_US, WIDE_BIN_US))
    # Hex to [looks, matches, chance matches].
    aircraft: dict[str, list[int]] = field(default_factory=dict)


@dataclass(slots=True)
class _Seen:
    """What the open bucket has already counted of one aircraft."""

    matched: bool = False
    chance: bool = False
    wide: int = 0
    wide_chance: int = 0


@dataclass(slots=True)
class _Node:
    """One node's open bucket."""

    epoch: int
    bucket: int = -1
    # The day the bucket's looks count on, also when it runs past midnight.
    day: str = ""
    minute: int = -1
    last_frame: float = 0.0
    seen: dict[str, _Seen] = field(default_factory=dict)


_Key = tuple[str, int, str]

_lock = threading.Lock()
_nodes: dict[str, _Node] = {}
# Counted and not yet written, by (node_id, epoch, day).
_pending: dict[_Key, _Tally] = {}


def observe(node_id: str, frame: dict) -> None:
    """Count one frame of a node on probation. Called from the frame workers' threads."""
    epoch = probation.held_epoch(node_id)
    if epoch is None:
        return
    detections = len(frame.get("delay") or ())
    looks = shadow_claiming.looks(node_id, frame)
    bucket = int(frame.get("timestamp", 0)) // BUCKET_MS
    now = time.time()
    day = datetime.fromtimestamp(now, UTC).date().isoformat()
    minute = int(now // 60)

    with _lock:
        node = _nodes.get(node_id)
        if node is None or node.epoch != epoch:
            node = _nodes[node_id] = _Node(epoch)
        node.last_frame = now
        tally = _tally((node_id, epoch, day))
        tally.frames += 1
        tally.detections += detections
        if minute != node.minute:
            node.minute = minute
            tally.minutes_online += 1
        # A frame older than the open bucket has none to count in: its own is closed.
        if not looks or bucket < node.bucket:
            return
        if bucket > node.bucket:
            node.bucket, node.day, node.seen = bucket, day, {}
        tally = _tally((node_id, epoch, node.day))
        for look in looks:
            _count(tally, node.seen, look)


def _tally(key: _Key) -> _Tally:
    """The row's pending counts. Under the lock."""
    tally = _pending.get(key)
    if tally is None:
        tally = _pending[key] = _Tally()
    return tally


def _count(tally: _Tally, seen: dict[str, _Seen], look: Look) -> None:
    """Add what this frame is the first in the bucket to show of one aircraft."""
    aircraft = tally.aircraft.get(look.hex)
    if aircraft is None and len(tally.aircraft) < MAX_AIRCRAFT:
        aircraft = tally.aircraft[look.hex] = [0, 0, 0]
    counts = aircraft or [0, 0, 0]

    already = seen.get(look.hex)
    if already is None:
        already = seen[look.hex] = _Seen()
        tally.looks += 1
        counts[0] += 1
    if look.match is not None and not already.matched:
        already.matched = True
        tally.matches += 1
        counts[1] += 1
        tally.delay_error_sum += look.match.delay_us
        tally.delay_error_sq_sum += look.match.delay_us**2
        tally.doppler_error_sum += look.match.doppler_hz
        tally.doppler_error_sq_sum += look.match.doppler_hz**2
        _count_error(tally, 0, look.match)
    if look.chance is not None and not already.chance:
        already.chance = True
        tally.chance_matches += 1
        counts[2] += 1
        _count_error(tally, 1, look.chance)
    _count_bits(tally.wide_delay_histogram[0], look.wide & ~already.wide)
    _count_bits(tally.wide_delay_histogram[1], look.wide_chance & ~already.wide_chance)
    already.wide |= look.wide
    already.wide_chance |= look.wide_chance


def _count_error(tally: _Tally, row: int, error: Error) -> None:
    for bins, value, limit, width in (
        (tally.delay_histogram[row], error.delay_us, DELAY_LIMIT_US, DELAY_BIN_US),
        (tally.doppler_histogram[row], error.doppler_hz, DOPPLER_LIMIT_HZ, DOPPLER_BIN_HZ),
    ):
        # An error on the gate's far edge falls into the last bin.
        bins[min(int((value + limit) // width), len(bins) - 1)] += 1


def _count_bits(bins: list[int], bits: int) -> None:
    while bits:
        lowest = bits & -bits
        bins[lowest.bit_length() - 1] += 1
        bits ^= lowest


def _add(into: _Tally | ProbationEvidence, tally: _Tally) -> None:
    """Add a tally to another or to a stored row, whose JSON columns must be given new objects."""
    for name in _COUNTS:
        setattr(into, name, getattr(into, name) + getattr(tally, name))
    for name in _HISTOGRAMS:
        setattr(into, name, _add_bins(getattr(into, name), getattr(tally, name)))
    aircraft = dict(into.aircraft)
    for hexn, counts in tally.aircraft.items():
        if hexn in aircraft or len(aircraft) < MAX_AIRCRAFT:
            aircraft[hexn] = [a + b for a, b in zip(aircraft.get(hexn, (0, 0, 0)), counts, strict=True)]
    into.aircraft = aircraft


def _add_bins(held: list, more: list) -> list:
    # A row just inserted holds none.
    return np.add(held, more).tolist() if held else more


async def flush_evidence() -> int:
    """Add the pending counts to the stored rows. Returns how many rows were written.

    A failed write puts its counts back for the next flush and re-raises. A
    cancelled one is let finish first, or nobody would know whether the counts
    are stored and they would be lost or counted twice.
    """
    global _pending
    with _lock:
        batch, _pending = _pending, {}
        for node_id in [n for n, node in _nodes.items() if time.time() - node.last_frame > IDLE_S]:
            del _nodes[node_id]
    if not batch:
        return 0
    return await to_completion(_store(batch), log=logger, label="probation evidence flush")


async def _store(batch: dict[_Key, _Tally]) -> int:
    try:
        return await _write(batch)
    except BaseException:
        with _lock:
            for key, tally in batch.items():
                _add(_tally(key), tally)
        raise


async def _write(batch: dict[_Key, _Tally]) -> int:
    now = datetime.now(UTC)
    columns = ["node_id", "epoch", "day", "updated_at"]
    async with core.users.async_session_maker() as session, session.begin():
        for node_id, epoch, day in batch:
            # Written first, so SQLite's write lock is held before a row is read
            # to be added to. A node whose own row is gone gets none here.
            row = select(Node.node_id, literal(epoch), literal(day), literal(now, ProbationEvidence.updated_at.type))
            await session.execute(
                sqlite_insert(ProbationEvidence)
                .from_select(columns, row.where(Node.node_id == node_id))
                .on_conflict_do_nothing()
            )
        key = tuple_(ProbationEvidence.node_id, ProbationEvidence.epoch, ProbationEvidence.day)
        rows = (await session.scalars(select(ProbationEvidence).where(key.in_(list(batch))))).all()
        for stored in rows:
            _add(stored, batch[(stored.node_id, stored.epoch, stored.day)])
            stored.updated_at = now
    return len(rows)


async def forget_left_epochs() -> None:
    """Delete the days of epochs the nodes have left, KEEP_LEFT_DAYS after them. The current epoch's days stay."""
    oldest = (datetime.now(UTC).date() - timedelta(days=KEEP_LEFT_DAYS)).isoformat()
    current = or_(
        *(
            exists().where(held.node_id == ProbationEvidence.node_id, held.epoch == ProbationEvidence.epoch)
            for held in (Desktop, PolledRadar)
        )
    )
    async with core.users.async_session_maker() as session, session.begin():
        await session.execute(delete(ProbationEvidence).where(ProbationEvidence.day < oldest, ~current))


async def evidence_flush_task() -> None:
    """Flush the counts every EVIDENCE_FLUSH_INTERVAL_S until cancelled, and tidy up once a day.

    Whoever cancels it calls flush_evidence() once more, or up to an interval
    of counts is lost.
    """
    tidied = None
    while True:
        await asyncio.sleep(EVIDENCE_FLUSH_INTERVAL_S)
        try:
            await flush_evidence()
            today = datetime.now(UTC).date()
            if tidied != today:
                await to_completion(forget_left_epochs(), log=logger, label="probation evidence tidying")
                tidied = today
            state.task_last_success["probation_evidence_flush"] = time.time()
        except Exception:
            state.bump_task_error("probation_evidence_flush")
            logger.exception("Probation evidence flush failed")


async def summaries(session: AsyncSession, epochs: Mapping[str, int]) -> dict[str, dict[str, Any]]:
    """Each node's evidence in exactly the epoch named, all its days added up; absent without a row."""
    evidence = ProbationEvidence
    numbers = [getattr(evidence, name) for name in (*_COUNTS, *_HISTOGRAMS)]
    rows = await session.execute(
        select(evidence.node_id, evidence.day, evidence.updated_at, *numbers)
        .where(tuple_(evidence.node_id, evidence.epoch).in_(list(epochs.items())))
        .order_by(evidence.day)
    )
    days: dict[str, list[Any]] = {}
    for row in rows:
        days.setdefault(row.node_id, []).append(row)

    newest = [(node_id, epochs[node_id], row.day) for node_id, held in days.items() for row in held[-AIRCRAFT_DAYS:]]
    maps = await session.execute(
        select(evidence.node_id, evidence.aircraft).where(
            tuple_(evidence.node_id, evidence.epoch, evidence.day).in_(newest)
        )
    )
    aircraft: dict[str, dict[str, np.ndarray]] = {node_id: {} for node_id in days}
    for node_id, held in maps:
        for hexn, counts in held.items():
            aircraft[node_id][hexn] = aircraft[node_id].get(hexn, 0) + np.array(counts)

    return {
        node_id: _summary(held, list(aircraft[node_id].values()))
        | {
            "epoch": epochs[node_id],
            "first_day": held[0].day,
            "updated_at": max(row.updated_at for row in held).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        for node_id, held in days.items()
    }


def _summary(days: list[Any], aircraft: list[np.ndarray]) -> dict[str, Any]:
    total = {name: sum(getattr(row, name) for row in days) for name in _COUNTS}
    wide = np.sum([row.wide_delay_histogram for row in days], axis=0)
    expected = [counts for counts in aircraft if counts[0] >= EXPECTED_LOOKS]
    matched, chance = (
        sum(1 for counts in expected if counts[column] >= MATCHED_SHARE * counts[0]) for column in (1, 2)
    )
    verdict, offset_us = _position(wide, total["looks"], total["detections"], len(aircraft))
    return {
        "frames": total["frames"],
        "detections": total["detections"],
        "minutes_online": total["minutes_online"],
        "aircraft": {"expected": len(expected), "matched": matched, "chance": chance},
        "looks": {"expected": total["looks"], "matched": total["matches"], "chance": total["chance_matches"]},
        "delay_us": _spread(total["matches"], total["delay_error_sum"], total["delay_error_sq_sum"]),
        "doppler_hz": _spread(total["matches"], total["doppler_error_sum"], total["doppler_error_sq_sum"]),
        "position": {"verdict": verdict, "offset_us": offset_us},
    }


def _spread(n: int, total: float, squares: float) -> dict[str, Any]:
    if not n:
        return {"n": 0, "mean": None, "rms": None}
    return {"n": n, "mean": round(total / n, 2), "rms": round(math.sqrt(squares / n), 2)}


class _Excess(NamedTuple):
    """Detections beyond what the decoy has in the same bins."""

    count: float
    sigma: float
    background: float

    @property
    def is_sure(self) -> bool:
        return self.count > 0 and self.count >= max(SURE_SIGMA * self.sigma, MIN_EXCESS * self.background)

    def exceeds(self, other: _Excess, share: float = 1.0) -> bool:
        """Whether `share` of this one is surely larger than the other."""
        return share * self.count - other.count >= LARGER_SIGMA * math.hypot(share * self.sigma, other.sigma)


_BIN_CENTERS = np.arange(-WIDE_WINDOW_US, WIDE_WINDOW_US, WIDE_BIN_US) + WIDE_BIN_US / 2


def _level(wide: np.ndarray, center_us: float) -> tuple[float, float]:
    """The node's own count over its decoy's far from `center_us`, and how sure that is.

    Not one: a radar reports less beside an echo at the echo's own Doppler.
    """
    own, decoy = wide[:, np.abs(_BIN_CENTERS - center_us) > AROUND_US[1]].sum(axis=1) + 1
    return own / decoy, own / decoy * math.sqrt(1 / own + 1 / decoy)


def _excess(wide: np.ndarray, center_us: float) -> tuple[_Excess, _Excess]:
    """What lies beside a prediction moved by `center_us`, and what lies around it."""
    level, level_sigma = _level(wide, center_us)
    distance = np.abs(_BIN_CENTERS - center_us)

    def beyond(bins: np.ndarray) -> _Excess:
        own, decoy = wide[:, bins].sum(axis=1)
        sigma = math.sqrt(own + level**2 * decoy + (decoy * level_sigma) ** 2)
        return _Excess(own - level * decoy, sigma, level * decoy)

    return beyond(distance < BESIDE_US), beyond((distance > AROUND_US[0]) & (distance < AROUND_US[1]))


def _offset(wide: np.ndarray) -> float | None:
    """Where measured minus predicted delay has one sharp peak, or None."""
    level, _ = _level(wide, 0.0)
    own, decoy = (np.convolve(row, np.ones(round(2 * BESIDE_US / WIDE_BIN_US)), "valid") for row in wide)
    center_us = float(np.argmax((own - level * decoy) / np.sqrt(own + level**2 * decoy + 1)))
    center_us = center_us * WIDE_BIN_US - WIDE_WINDOW_US + BESIDE_US
    beside, around = _excess(wide, center_us)
    if not (beside.is_sure and beside.exceeds(around, SHARP_SHARE)):
        return None
    level, _ = _level(wide, center_us)
    bins = np.abs(_BIN_CENTERS - center_us) < BESIDE_US
    weights = np.clip(wide[0, bins] - level * wide[1, bins], 0, None)
    return float(np.average(_BIN_CENTERS[bins], weights=weights))


def _position(wide: np.ndarray, looks: int, detections: int, aircraft: int) -> tuple[str, float | None]:
    """Whether the declared position explains what the node hears, and the delay it is off by if one does."""
    if looks < MIN_LOOKS or aircraft < MIN_AIRCRAFT:
        return "unclear", None
    offset_us = _offset(wide)
    if offset_us is not None:
        off = abs(offset_us)
        verdict = "fits" if off <= FITS_US else "does_not_fit" if off > OFF_US else "unclear"
        return verdict, round(offset_us, 1)
    beside, around = _excess(wide, 0.0)
    # Echoes of these aircraft, spread as a wrong position spreads them by bearing.
    if around.is_sure and around.exceeds(beside):
        return "does_not_fit", None
    # Hears plenty, and none of it is these aircraft.
    unheard = beside.count + LARGER_SIGMA * beside.sigma < UNHEARD_SHARE * looks
    if looks >= MANY_LOOKS and detections >= looks and unheard:
        return "does_not_fit", None
    return "unclear", None


def _reset_for_tests() -> None:
    """Forget everything held in memory. Tests only."""
    with _lock:
        _nodes.clear()
        _pending.clear()
