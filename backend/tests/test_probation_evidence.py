"""A node on probation, checked against the server's own ADS-B through the real frame path.

The sky is simulated: aircraft around the true receiver, each echoing at the
delay and Doppler its position gives there, between clutter.
"""

import asyncio
import random
from collections import deque
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from retina_analytics.association import NodeGeometry, predict_observation
from retina_analytics.constants import offset_latlon_m
from sqlalchemy import select

import core.users
from core import state
from core.nodes import ProbationEvidence
from pipeline.passive_radar import DEFAULT_NODE_CONFIG, PassiveRadarPipeline
from services import frame_processor, known_claiming, node_bias, probation_evidence, shadow_claiming
from services.frame_processor import process_one_frame
from tests.node_helpers import register_test_node
from tests.test_probation import _seed_polled

_NODE, _OTHER = "bla0a1b2c3d", "bla1f2e3d4c"
_CFG = {
    **{"rx_lat": 34.0, "rx_lon": -84.0, "rx_alt_ft": 900, "tx_lat": 33.8, "tx_lon": -83.8, "tx_alt_ft": 1500},
    **{"fc_hz": 195e6, "max_range_km": 60.0},
}
_CFG_5_KM_OFF = _CFG | dict(zip(("rx_lat", "rx_lon"), offset_latlon_m(34.0, -84.0, 5000.0, 0.0), strict=True))
_TRUE = NodeGeometry(_NODE, 34.0, -84.0, 0.27432, 33.8, -83.8, 0.4572)


@pytest.fixture(autouse=True)
def _clean():
    _seed_polled(**{_NODE: "probation", _OTHER: "probation"})


def _sky(buckets: int, *, echoes: bool = True, start: int = 0):
    """Yield a frame at a time, three a bucket, with the ADS-B cache filled for it."""
    for bucket in range(start, start + buckets):
        rng = random.Random(bucket)
        ts_ms = 1_700_000_000_000 + bucket * 10_000
        flying = {}
        for n in range(24):
            lat, lon = offset_latlon_m(34.0, -84.0, rng.uniform(-3e4, 3e4), rng.uniform(-3e4, 3e4))
            fix = {"hex": f"a000{n:02x}", "lat": lat, "lon": lon, "world": "real"}
            fix |= {"alt_baro": rng.uniform(5e3, 38e3), "gs": rng.uniform(250, 480), "track": rng.uniform(0, 360)}
            fix["last_seen_ms"] = ts_ms
            flying[fix["hex"]] = fix | state.adsb_derived_fields(fix)
        state.adsb_aircraft.update(flying)
        for after_s in (1, 4, 7):
            heard = [(rng.uniform(2, 200), rng.uniform(-300, 300)) for _ in range(10)]
            for fix in flying.values() if echoes else ():
                east, north = fix["vel_east"], fix["vel_north"]
                at = offset_latlon_m(fix["lat"], fix["lon"], east * after_s, north * after_s)
                delay, doppler = predict_observation(_TRUE, *at, fix["alt_m"] / 1000, east, north)
                heard.append((delay + rng.gauss(0, 0.3), doppler + rng.gauss(0, 2)))
            frame = {"timestamp": ts_ms + after_s * 1000, "snr": [15.0] * len(heard)}
            frame["delay"], frame["doppler"] = (list(column) for column in zip(*heard, strict=True))
            yield frame


def _summaries() -> dict[str, dict]:
    async def _go():
        async with core.users.async_session_maker() as session:
            return await probation_evidence.summaries(session, {_NODE: 1, _OTHER: 1})

    # Left out: what the clock decides.
    clock = {"minutes_online", "updated_at", "first_day"}
    return {node_id: {k: e[k] for k in e.keys() - clock} for node_id, e in asyncio.run(_go()).items()}


def _judge(frames, node_id: str = _NODE, declared: dict = _CFG) -> dict:
    register_test_node(node_id, declared)
    default = PassiveRadarPipeline(DEFAULT_NODE_CONFIG)
    for frame in frames:
        process_one_frame(node_id, frame, default)
    asyncio.run(probation_evidence.flush_evidence())
    return _summaries()[node_id]


def test_the_verdict_follows_the_declared_position():
    right = _judge(_sky(40))
    assert right["position"]["verdict"] == "fits" and abs(right["position"]["offset_us"]) < 0.5
    assert abs(right["delay_us"]["mean"]) < 0.5 and right["aircraft"]["matched"] == 24
    # An aircraft counts once a bucket, however many of its three frames show it.
    assert right["frames"] == 120 and 700 < right["looks"]["expected"] <= 24 * 40
    assert right["looks"]["matched"] > 1.5 * right["looks"]["chance"]
    wrong = _judge(_sky(40), _OTHER, _CFG_5_KM_OFF)
    assert wrong["position"] == {"verdict": "does_not_fit", "offset_us": None}


def test_clutter_matches_no_better_than_the_decoy():
    clutter = _judge(_sky(80, echoes=False))
    matched, chance = clutter["looks"]["matched"], clutter["looks"]["chance"]
    assert chance > 50 and abs(matched - chance) < 4 * (matched + chance) ** 0.5
    assert clutter["position"]["verdict"] != "fits"


def test_the_frames_own_adsb_changes_nothing():
    # Every detection tagged as one aircraft that is really elsewhere.
    tag = {"hex": "a00000", "lat": 34.1, "lon": -84.1, "alt_baro": 30000, "gs": 400, "track": 90}
    tagged = (f | {"adsb": [tag] * len(f["delay"]), "adsb_hex": ["a00000"] * len(f["delay"])} for f in _sky(10))
    assert _judge(tagged) == _judge(_sky(10), _OTHER)


def test_counts_survive_a_restart_and_a_failed_write(monkeypatch):
    whole = _judge(_sky(6), _OTHER)
    _judge(_sky(3))
    probation_evidence._reset_for_tests()
    with monkeypatch.context() as broken, pytest.raises(RuntimeError):
        broken.setattr(core.users, "async_session_maker", Mock(side_effect=RuntimeError))
        _judge(_sky(1, start=3))
    assert _judge(_sky(2, start=4)) == whole


def test_observing_changes_no_shared_state():
    def _shared() -> dict[str, str]:
        plain = {k: repr(v) for k, v in vars(state).items() if isinstance(v, int | float | dict | set | list | deque)}
        kept = [known_claiming._claim_streaks, node_bias._node_bias, frame_processor._archive_buffer]
        kept += [state.solver_queue.qsize(), state.node_analytics.get_all_summaries()]
        return plain | {"kept": repr(kept)}

    register_test_node(_NODE, _CFG)
    frame = next(_sky(1))
    sent, before = repr(frame), _shared()
    probation_evidence.observe(_NODE, frame)
    assert (repr(frame), _shared()) == (sent, before)
    asyncio.run(probation_evidence.flush_evidence())
    assert _summaries()[_NODE]["looks"]["matched"] > 10


def test_a_failure_costs_the_node_no_frame(monkeypatch):
    monkeypatch.setattr(shadow_claiming, "looks", Mock(side_effect=RuntimeError))
    register_test_node(_NODE, _CFG)
    tracked = []
    monkeypatch.setattr(PassiveRadarPipeline, "process_frame", lambda _self, frame: tracked.append(frame))
    process_one_frame(_NODE, next(_sky(1)), PassiveRadarPipeline(DEFAULT_NODE_CONFIG))
    assert len(tracked) == 1 and state.node_analytics.metrics[_NODE].total_frames == 1


def test_no_count_is_lost_or_doubled_between_threads_and_flushes():
    for node_id in (_NODE, _OTHER):
        register_test_node(node_id, _CFG)
    frames = list(_sky(1)) * 200

    def _send(node_id: str) -> None:
        for frame in frames:
            probation_evidence.observe(node_id, frame)

    async def _flush_while_they_run() -> int:
        senders = asyncio.gather(*(asyncio.to_thread(_send, node_id) for node_id in (_NODE, _OTHER)))
        written = 0
        while not senders.done():
            await asyncio.sleep(0)
            written += await probation_evidence.flush_evidence()
        return written + await probation_evidence.flush_evidence()

    assert asyncio.run(_flush_while_they_run()) > 4
    one, other = _summaries().values()
    assert one == other and one["frames"] == 600 and one["detections"] == sum(len(f["delay"]) for f in frames)


def test_only_the_old_days_of_a_left_epoch_are_deleted():
    now = datetime.now(UTC)
    old, recent = ((now - timedelta(days=age)).date().isoformat() for age in (91, 89))

    async def _go() -> set[tuple[int, str]]:
        async with core.users.async_session_maker() as session:
            for epoch, day in ((0, old), (0, recent), (1, old)):
                session.add(ProbationEvidence(node_id=_NODE, epoch=epoch, day=day, updated_at=now))
            await session.commit()
            await probation_evidence.forget_left_epochs()
            return {(row.epoch, row.day) for row in await session.scalars(select(ProbationEvidence))}

    assert asyncio.run(_go()) == {(0, recent), (1, old)}
