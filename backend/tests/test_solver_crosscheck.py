"""Tests for the delay-and-Doppler cross-check's shadow stage (solver.py's
_crosscheck_shadow) and its block in the Solver Report.

The stage itself — which nodes of a candidate one aircraft could have
produced — is retina_geolocator.crosscheck, tested in that library.  This
module pins the wiring: in shadow mode the stage runs once per candidate, is
handed the candidate's own measurements plus its pool's on one epoch, and what
it would have done goes on the history record; the solve, and everything that
publishes, sees exactly what it would have seen with the stage off.
"""

import copy
import math
import time

import pytest
from retina_geolocator.constants import C_KM_S, C_KM_US
from retina_geolocator.multinode_solver import _enu_km_to_lla

from core import state
from services import solver_report
from services.tasks import solver as solver_mod

LAT, LON = 35.0, -82.0


def _stub_result(node_ids, rms_delay=0.5, **overrides):
    """A solve_multinode-shaped success dict.  Same helper as test_solver_consensus.py."""
    result = {
        "success": True,
        "lat": LAT,
        "lon": LON,
        "alt_m": 9000.0,
        "timestamp_ms": int(time.time() * 1000),
        "vel_east": 0.0,
        "vel_north": 0.0,
        "rms_delay": rms_delay,
        "rms_doppler": 5.0,
        "n_nodes": len(node_ids),
        "n_measurements": len(node_ids),
        "contributing_node_ids": list(node_ids),
    }
    result.update(overrides)
    return result


def _s_in(node_ids, **overrides):
    s_in = {
        "initial_guess": {"lat": LAT, "lon": LON, "alt_km": 9.0},
        "measurements": [{"node_id": nid, "delay_us": 10.0, "doppler_hz": 1.0, "snr": 15.0} for nid in node_ids],
        "n_nodes": len(node_ids),
        "timestamp_ms": int(time.time() * 1000),
    }
    s_in.update(overrides)
    return s_in


def _recording_solve_fn(result_for, seen: list):
    """solve_fn that records every input it is handed and answers from
    result_for(node ids).  What it saw is the proof of what reached the LM."""

    def fn(s_in, node_cfgs):
        seen.append(copy.deepcopy(s_in))
        return result_for([m["node_id"] for m in s_in["measurements"]])

    return fn


def _stub_crosscheck_fn(selection, calls: list):
    """crosscheck_fn stub: records its arguments and returns `selection`, or
    raises it when it is an exception."""

    def fn(s_in, node_cfgs, pool_node_ids, delay_gate_us, doppler_gate_hz, min_widen):
        calls.append(
            {
                "s_in": copy.deepcopy(s_in),
                "node_cfgs": dict(node_cfgs),
                "pool_node_ids": list(pool_node_ids),
                "gates": (delay_gate_us, doppler_gate_hz, min_widen),
            }
        )
        if isinstance(selection, Exception):
            raise selection
        return copy.deepcopy(selection)

    return fn


def _selection(node_ids, input_node_ids, outcome="agreed", pool_node_ids=(), **overrides):
    """A select_crosscheck-shaped selection dict."""
    kept = set(node_ids)
    sel = {
        "outcome": outcome,
        "node_ids": sorted(node_ids),
        "input_node_ids": sorted(input_node_ids),
        "pool_node_ids": sorted(pool_node_ids),
        "dropped_node_ids": sorted(set(input_node_ids) - kept),
        "adopted_node_ids": sorted(kept & set(pool_node_ids)),
        "lat": LAT,
        "lon": LON,
        "alt_km": 9.0,
        "speed_ms": 200.0,
        "node_residuals": {nid: [0.1, 2.0] for nid in [*input_node_ids, *pool_node_ids]},
        "max_delay_res_us": 0.1,
        "max_doppler_res_hz": 2.0,
        "n_pairs": 3,
        "n_candidates": 5,
        "delay_gate_us": 3.0,
        "doppler_gate_hz": 60.0,
    }
    sel.update(overrides)
    return sel


class _Base:
    def setup_method(self):
        state._reset_for_tests()
        solver_mod._reset_for_tests()

    def teardown_method(self):
        solver_mod._reset_for_tests()

    def _run(self, s_in, solve_fn, crosscheck_fn, cfgs=None, **kwargs):
        return solver_mod._process_solver_item(
            (s_in, cfgs or {}, time.time()), solve_fn, crosscheck_fn=crosscheck_fn, **kwargs
        )


class TestShadowRecordsWithoutActing(_Base):
    def test_records_the_verdict_and_solves_the_unfiltered_candidate(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        full = ["n1", "n2", "n3", "n4"]
        seen, calls = [], []

        result = self._run(
            _s_in(full),
            _recording_solve_fn(_stub_result, seen),
            _stub_crosscheck_fn(_selection(["n1", "n2", "n3"], full), calls),
        )

        assert result is not None and result["success"]
        assert result["contributing_node_ids"] == full
        assert len(calls) == 1
        # Every solve the LM ran was on all four nodes: the verdict dropped n4, the solver did not.
        assert seen and all([m["node_id"] for m in s["measurements"]] == full for s in seen)

        rec = state.mlat_solve_history[-1]
        assert rec["outcome"] == "published"
        meta = rec["crosscheck_meta"]
        assert meta["outcome"] == "agreed"
        assert meta["dropped_node_ids"] == ["n4"]
        assert meta["elapsed_ms"] >= 0.0
        assert state.solver_crosscheck_runs == 1
        assert state.solver_crosscheck_agreed == 1
        assert state.solver_crosscheck_would_strip == 1
        assert state.solver_crosscheck_would_adopt == 0

    def test_solver_sees_the_same_input_as_with_the_stage_off(self, monkeypatch):
        full = ["n1", "n2", "n3", "n4"]
        pool = [{"node_id": "n5", "track_id": "t5", "delay_us": 12.0, "doppler_hz": 3.0, "snr": 11.0}]
        cfgs = {nid: {"fc_hz": 100e6} for nid in [*full, "n5"]}
        runs = {}
        for mode in ("off", "shadow"):
            state._reset_for_tests()
            solver_mod._reset_for_tests()
            monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", mode)
            item = _s_in(full, pool_measurements=copy.deepcopy(pool), pool_n_nodes=5, timestamp_ms=1_700_000_000_000)
            before = copy.deepcopy(item)
            seen = []
            result = self._run(
                item,
                _recording_solve_fn(lambda ids: _stub_result(ids, timestamp_ms=1_700_000_000_000), seen),
                _stub_crosscheck_fn(_selection(["n1", "n2", "n5"], full, pool_node_ids=["n5"]), []),
                cfgs,
            )
            assert item == before  # the queued candidate is not edited in place
            runs[mode] = (seen, result, state.mlat_solve_history[-1])

        seen_off, result_off, rec_off = runs["off"]
        seen_shadow, result_shadow, rec_shadow = runs["shadow"]
        assert seen_shadow == seen_off
        assert result_shadow == result_off
        assert "crosscheck_meta" not in rec_off
        assert set(rec_shadow) - set(rec_off) == {"crosscheck_meta"}
        for key in ("outcome", "n_nodes", "contributing_node_ids", "lat", "lon", "solve_key", "adopt_meta"):
            assert rec_shadow.get(key) == rec_off.get(key)

    def test_off_is_the_default_and_never_runs(self):
        assert solver_mod._CROSSCHECK_MODE == "off"
        calls = []
        result = self._run(
            _s_in(["n1", "n2", "n3"]), _recording_solve_fn(_stub_result, []), _stub_crosscheck_fn(None, calls)
        )

        assert result is not None and result["success"]
        assert calls == []
        assert "crosscheck_meta" not in state.mlat_solve_history[-1]
        assert state.solver_crosscheck_runs == 0


class TestCandidates(_Base):
    """What the stage is handed."""

    def test_pool_measurements_join_as_voters(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_DELAY_GATE_US", 1.5)
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_DOPPLER_GATE_HZ", 25.0)
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MIN_WIDEN", 5)
        own = ["n1", "n2", "n3"]
        pool = [
            {"node_id": "n4", "track_id": "t4", "delay_us": 12.0, "doppler_hz": 3.0, "snr": 11.0},
            {"node_id": "n2", "track_id": "t2", "delay_us": 99.0, "doppler_hz": 3.0, "snr": 11.0},  # already a member
            {"node_id": "n5", "track_id": "t5", "delay_us": 13.0, "doppler_hz": None, "snr": 11.0},  # no Doppler
            {"node_id": "n6", "track_id": "t6", "delay_us": 14.0, "doppler_hz": 3.0, "snr": 11.0},  # no config
            {"node_id": "n4", "track_id": "t4b", "delay_us": 55.0, "doppler_hz": 3.0, "snr": 11.0},  # second for n4
        ]
        cfgs = {nid: {"fc_hz": 100e6} for nid in ("n1", "n2", "n3", "n4", "n5", "n9")}
        calls = []

        self._run(
            _s_in(own, pool_measurements=pool, pool_n_nodes=6, cv_epochs=[{"measurements": []}]),
            _recording_solve_fn(_stub_result, []),
            _stub_crosscheck_fn(_selection(own, own, pool_node_ids=["n4"]), calls),
            cfgs,
        )

        (call,) = calls
        assert [m["node_id"] for m in call["s_in"]["measurements"]] == ["n1", "n2", "n3", "n4"]
        assert call["s_in"]["measurements"][3] == {
            "node_id": "n4",
            "delay_us": 12.0,
            "doppler_hz": 3.0,
            "snr": 11.0,
            "t_s": None,
        }
        assert call["pool_node_ids"] == ["n4"]
        assert call["gates"] == (1.5, 25.0, 5)
        # Only what the stage reads crosses to the pool: no history, no provenance, no other node's config.
        assert set(call["s_in"]) == {"initial_guess", "measurements"}
        assert set(call["node_cfgs"]) == {"n1", "n2", "n3", "n4"}

    def test_two_node_candidate_runs_only_with_a_pool_voter(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        cfgs = {nid: {"fc_hz": 100e6} for nid in ("n1", "n2", "n3")}
        calls = []
        fn = _stub_crosscheck_fn(_selection(["n1", "n2", "n3"], ["n1", "n2"], "pair_uncorroborated", ["n3"]), calls)

        self._run(_s_in(["n1", "n2"]), _recording_solve_fn(_stub_result, []), fn, cfgs)
        assert calls == []
        assert all("crosscheck_meta" not in r for r in state.mlat_solve_history)

        pool = [{"node_id": "n3", "track_id": "t3", "delay_us": 12.0, "doppler_hz": 3.0, "snr": 11.0}]
        self._run(
            _s_in(["n1", "n2"], pool_measurements=pool, pool_n_nodes=3), _recording_solve_fn(_stub_result, []), fn, cfgs
        )
        assert len(calls) == 1
        assert [m["node_id"] for m in calls[0]["s_in"]["measurements"]] == ["n1", "n2", "n3"]
        assert state.solver_crosscheck_uncorroborated == 1

    def test_candidate_without_a_guess_never_runs(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        s_in = _s_in(["n1", "n2", "n3"])
        del s_in["initial_guess"]
        calls = []
        self._run(s_in, _recording_solve_fn(_stub_result, []), _stub_crosscheck_fn(None, calls))
        assert calls == []

    def _skewed(self, pool_t_s):
        """Three nodes sampled at 10, 11 and 11 s and a pool node at pool_t_s,
        all at 100 MHz, where 100 Hz of Doppler moves a delay 1 us per second."""
        s_in = _s_in(["n1", "n2", "n3"])
        for m, t_s in zip(s_in["measurements"], (10.0, 11.0, 11.0)):
            m.update(t_s=t_s, delay_us=50.0, doppler_hz=100.0)
        s_in["pool_measurements"] = [
            {"node_id": "n4", "track_id": "t4", "delay_us": 70.0, "doppler_hz": 100.0, "snr": 11.0, "t_s": pool_t_s}
        ]
        s_in["pool_n_nodes"] = 4
        return s_in, {nid: {"fc_hz": 100e6} for nid in ("n1", "n2", "n3", "n4")}

    def test_widened_set_is_aligned_once_from_the_raw_measurements(self, monkeypatch):
        """The pool node is the newest sample, so the stage's epoch (12 s) is
        not the candidate's own (11 s).  n1 has to move 2 s from where it was
        measured — not 1 s to the candidate's epoch and then 2 s more."""
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        monkeypatch.setattr(state, "SOLVER_EPOCH_ALIGN", True)
        s_in, cfgs = self._skewed(pool_t_s=12.0)
        seen, calls = [], []

        self._run(s_in, _recording_solve_fn(_stub_result, seen), _stub_crosscheck_fn(None, calls), cfgs)

        stage = {m["node_id"]: m["delay_us"] for m in calls[0]["s_in"]["measurements"]}
        assert stage == pytest.approx({"n1": 48.0, "n2": 49.0, "n3": 49.0, "n4": 70.0})
        # ...and the solve's own first input is aligned to the candidate's epoch, as it always was.
        assert {m["node_id"]: m["delay_us"] for m in seen[0]["measurements"]} == pytest.approx(
            {"n1": 49.0, "n2": 50.0, "n3": 50.0}
        )

    def test_pool_measurement_that_cannot_be_aligned_is_left_out(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        monkeypatch.setattr(state, "SOLVER_EPOCH_ALIGN", True)
        s_in, cfgs = self._skewed(pool_t_s=None)
        calls = []

        self._run(s_in, _recording_solve_fn(_stub_result, []), _stub_crosscheck_fn(None, calls), cfgs)

        assert [m["node_id"] for m in calls[0]["s_in"]["measurements"]] == ["n1", "n2", "n3"]
        assert calls[0]["pool_node_ids"] == []
        # The stage skipped it quietly rather than tripping the solver's own alignment counter.
        assert state.solver_epoch_align_skipped == 0


class TestFailuresNeverCostTheSolve(_Base):
    def test_raising_stage_is_recorded_and_the_solve_publishes(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        result = self._run(
            _s_in(["n1", "n2", "n3"]),
            _recording_solve_fn(_stub_result, []),
            _stub_crosscheck_fn(RuntimeError("stub crosscheck raise"), []),
        )

        assert result is not None and result["success"]
        rec = state.mlat_solve_history[-1]
        assert rec["outcome"] == "published"
        assert rec["crosscheck_meta"] == {"outcome": "error"}
        assert state.solver_crosscheck_fallback == 1
        assert state.solver_crosscheck_runs == 0

    def test_abstaining_stage_is_recorded(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        self._run(_s_in(["n1", "n2", "n3"]), _recording_solve_fn(_stub_result, []), _stub_crosscheck_fn(None, []))

        assert state.mlat_solve_history[-1]["crosscheck_meta"]["outcome"] == "abstained"
        assert state.solver_crosscheck_fallback == 1


class TestMetaOnEveryRecord(_Base):
    def test_rejected_solve_carries_the_verdict(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        nodes = ["n1", "n2", "n3"]
        self._run(
            _s_in(nodes),
            _recording_solve_fn(lambda ids: _stub_result(ids, rms_delay=9.0), []),
            _stub_crosscheck_fn(_selection([], nodes, "no_agreement"), []),
        )

        rec = state.mlat_solve_history[-1]
        assert rec["outcome"] == "rejected_rms_delay"
        assert rec["crosscheck_meta"]["outcome"] == "no_agreement"
        assert state.solver_crosscheck_no_agreement == 1

    def test_unconverged_solve_carries_the_verdict(self, monkeypatch):
        """Free-altitude mode, where a solve that did not converge comes back
        as a result rather than as nothing (the sweep returns None)."""
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        monkeypatch.setattr(state, "SOLVER_ALT_MODE", "free")
        nodes = ["n1", "n2", "n3"]
        self._run(
            _s_in(nodes),
            _recording_solve_fn(_stub_result, []),
            _stub_crosscheck_fn(_selection(nodes, nodes), []),
            multistart_fn=lambda s_in, node_cfgs, alt_starts_km: {"success": False},
        )

        rec = state.mlat_solve_history[-1]
        assert rec["outcome"] == "unconverged"
        assert rec["crosscheck_meta"]["outcome"] == "agreed"

    def test_adoption_is_counted(self, monkeypatch):
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        own = ["n1", "n2", "n3"]
        pool = [{"node_id": "n4", "track_id": "t4", "delay_us": 12.0, "doppler_hz": 3.0, "snr": 11.0}]
        self._run(
            _s_in(own, pool_measurements=pool, pool_n_nodes=4),
            _recording_solve_fn(_stub_result, []),
            _stub_crosscheck_fn(_selection([*own, "n4"], own, pool_node_ids=["n4"]), []),
            {nid: {"fc_hz": 100e6} for nid in [*own, "n4"]},
        )

        assert state.solver_crosscheck_would_adopt == 1
        assert state.solver_crosscheck_would_strip == 0


# ── The real stage, through the default pool wrapper ─────────────────────────

_REF = (40.0, -100.0)  # nowhere in particular
_LAYOUT = {
    "n1": ((-32.0, 10.0, 0.30), (18.0, 52.0, 0.50), 98.1e6),
    "n2": ((28.0, 22.0, 0.25), (-40.0, 30.0, 0.45), 101.5e6),
    "n3": ((35.0, -18.0, 0.35), (-15.0, -55.0, 0.60), 94.7e6),
    "n4": ((-8.0, -36.0, 0.20), (44.0, 6.0, 0.40), 105.3e6),
    "n5": ((-38.0, -20.0, 0.30), (10.0, 40.0, 0.55), 92.9e6),
}


def _real_cfg(rx, tx, fc):
    rl, tl = _enu_km_to_lla(*rx, *_REF, 0.0), _enu_km_to_lla(*tx, *_REF, 0.0)
    return {
        "rx_lat": rl[0],
        "rx_lon": rl[1],
        "rx_alt_ft": rl[2] / 0.3048,
        "tx_lat": tl[0],
        "tx_lon": tl[1],
        "tx_alt_ft": tl[2] / 0.3048,
        "fc_hz": fc,
    }


def _real_meas(nid, pos, vel_ms):
    rx, tx, fc = _LAYOUT[nid]

    def range_sum(p):
        return math.dist(p, tx) + math.dist(p, rx)

    dt = 1e-3
    moved = tuple(p + v * 1e-3 * dt for p, v in zip(pos, vel_ms))
    return {
        "node_id": nid,
        "delay_us": (range_sum(pos) - math.dist(rx, tx)) / C_KM_US,
        "doppler_hz": -(fc / C_KM_S) * (range_sum(moved) - range_sum(pos)) / dt,
        "snr": 15.0,
    }


class TestRealStage(_Base):
    def test_default_wrapper_runs_the_library_stage(self, monkeypatch):
        """No stub: solver_pool._pool_select_crosscheck, inline (tests run no
        process pool), on a scene where n5 is looking at a different aircraft."""
        monkeypatch.setattr(solver_mod, "_CROSSCHECK_MODE", "shadow")
        cfgs = {nid: _real_cfg(*spec) for nid, spec in _LAYOUT.items()}
        aircraft, other = (4.0, -3.0, 8.0), (-14.0, 15.0, 4.5)
        meas = [_real_meas(nid, aircraft, (180.0, 60.0, 0.0)) for nid in ("n1", "n2", "n3", "n4")]
        meas.append(_real_meas("n5", other, (-90.0, -200.0, 0.0)))
        lat, lon, _ = _enu_km_to_lla(6.0, -5.0, 0.0, *_REF, 0.0)
        s_in = {
            "initial_guess": {"lat": lat, "lon": lon, "alt_km": 6.0},
            "initial_velocity": {"vel_east_ms": 0.0, "vel_north_ms": 0.0},
            "measurements": meas,
            "n_nodes": 5,
            "timestamp_ms": int(time.time() * 1000),
        }

        # Whatever the gates make of the stub's solve, the record carries the verdict.
        solver_mod._process_solver_item((s_in, cfgs, time.time()), _recording_solve_fn(_stub_result, []))

        meta = state.mlat_solve_history[-1]["crosscheck_meta"]
        assert meta["outcome"] == "agreed"
        assert meta["node_ids"] == ["n1", "n2", "n3", "n4"]
        assert meta["dropped_node_ids"] == ["n5"]
        assert sorted(meta["node_residuals"]) == ["n1", "n2", "n3", "n4", "n5"]
        assert meta["alt_km"] == pytest.approx(8.0, abs=0.1)
        assert (meta["delay_gate_us"], meta["doppler_gate_hz"]) == (3.0, 60.0)


# ── Solver Report block ──────────────────────────────────────────────────────


def _report_rec(meta, contributing, foreign=None, solve_key="mn-dark-1", adsb_hex=None, trimmed=None):
    rec = {
        "ts_ms": int(time.time() * 1000),
        "outcome": "published",
        "n_nodes": len(contributing),
        "contributing_node_ids": list(contributing),
        "solve_key": solve_key,
        "adsb_hex": adsb_hex,
        "crosscheck_meta": meta,
    }
    if foreign is not None:
        rec["foreign_node_ids"] = list(foreign)
        rec["contaminated"] = bool(foreign)
    if trimmed:
        rec["trimmed_node_ids"] = list(trimmed)
    return rec


class TestReportBlock:
    def setup_method(self):
        state._reset_for_tests()

    def test_empty_window(self):
        out = solver_report._crosscheck([{"ts_ms": 1, "outcome": "published"}])

        assert out["mode"] == "off"
        assert (out["delay_gate_us"], out["doppler_gate_hz"], out["min_widen"]) == (3.0, 60.0, 4)
        assert out["window"]["records"] == 0
        assert out["window"]["elapsed_ms"] is None
        assert out["window"]["residuals"]["genuine"] == {"nodes": 0, "delay_us": None, "doppler_hz": None}

    def test_since_boot_counters(self):
        state.solver_crosscheck_runs = 9
        state.solver_crosscheck_agreed = 5
        state.solver_crosscheck_would_strip = 3
        state.solver_crosscheck_would_adopt = 2
        state.solver_crosscheck_uncorroborated = 1
        state.solver_crosscheck_no_agreement = 3
        state.solver_crosscheck_fallback = 4

        assert solver_report._crosscheck([])["since_boot"] == {
            "runs": 9,
            "agreed": 5,
            "would_strip": 3,
            "would_adopt": 2,
            "uncorroborated": 1,
            "no_agreement": 3,
            "fallback": 4,
        }

    def test_verdicts_scored_against_the_contamination_stamp(self):
        own = ["s1", "s2", "s3", "s4"]
        records = [
            # contaminated (s4 foreign): the verdict leaves it out, keeps it, refuses the candidate
            _report_rec(_selection(["s1", "s2", "s3"], own), own, foreign=["s4"]),
            _report_rec(_selection(own, own), own, foreign=["s4"]),
            _report_rec(_selection([], own, "no_agreement"), own, foreign=["s4"]),
            # clean: left alone, a node dropped, refused as an uncorroborated pair
            _report_rec(_selection(own, own), own, foreign=[]),
            _report_rec(_selection(["s1", "s2", "s3"], own), own, foreign=[]),
            _report_rec(_selection(["s1", "s2", "s3"], ["s1", "s2"], "pair_uncorroborated", ["s3"]), own, foreign=[]),
            # no ground truth, and no verdict: counted as records, scored nowhere
            _report_rec(_selection(own, own), own),
            _report_rec({"outcome": "error"}, own, foreign=["s4"]),
            _report_rec({"outcome": "abstained", "elapsed_ms": 4.0}, own, foreign=[]),
        ]

        window = solver_report._crosscheck(records)["window"]

        assert window["records"] == 9
        assert window["outcomes"] == {
            "abstained": 1,
            "agreed": 5,
            "error": 1,
            "no_agreement": 1,
            "pair_uncorroborated": 1,
        }
        assert window["would_strip"] == 2
        assert window["vs_contamination"] == {
            "contaminated": {
                "records": 3,
                "foreign_excluded": 1,
                "foreign_kept": 1,
                "uncorroborated": 0,
                "no_agreement": 1,
            },
            "clean": {"records": 3, "unchanged": 1, "node_dropped": 1, "uncorroborated": 1, "no_agreement": 0},
        }

    def test_adopted_foreign_pool_node_counts_as_kept(self):
        """The stamp judges the nodes the SOLVE used, which can include a pool
        node production adopted; a verdict that would adopt it too kept it."""
        own = ["s1", "s2", "s3"]
        rec = _report_rec(_selection([*own, "s9"], own, pool_node_ids=["s9"]), [*own, "s9"], foreign=["s9"])

        assert solver_report._crosscheck([rec])["window"]["vs_contamination"]["contaminated"] == {
            "records": 1,
            "foreign_excluded": 0,
            "foreign_kept": 1,
            "uncorroborated": 0,
            "no_agreement": 0,
        }

    def test_residuals_split_genuine_from_foreign_on_an_uncontaminated_reference(self):
        own = ["s1", "s2", "s3", "s4"]
        clean_ref = _selection(
            ["s1", "s2", "s3"],
            own,
            node_residuals={"s1": [0.2, -3.0], "s2": [-0.4, 5.0], "s3": [0.1, 1.0], "s4": [-12.0, 140.0]},
        )
        # Its agreeing set holds the foreign node, so nothing is read off it.
        bad_ref = _selection(own, own, node_residuals={nid: [2.5, 50.0] for nid in own})
        # A trimmed node was judged by the stamp too.
        trimmed = _selection(
            ["s1", "s2", "s3"],
            own,
            node_residuals={"s1": [0.3, 2.0], "s2": [0.3, 2.0], "s3": [0.3, 2.0], "s4": [8.0, -90.0]},
        )
        records = [
            _report_rec(clean_ref, own, foreign=["s4"]),
            _report_rec(bad_ref, own, foreign=["s4"]),
            _report_rec(trimmed, ["s1", "s2", "s3"], foreign=["s4"], trimmed=["s4"]),
        ]

        res = solver_report._crosscheck(records)["window"]["residuals"]

        assert res["genuine"]["nodes"] == 6
        assert res["genuine"]["delay_us"] == {"p50": 0.3, "p90": 0.4, "p99": 0.4}
        assert res["genuine"]["doppler_hz"] == {"p50": 2.0, "p90": 5.0, "p99": 5.0}
        assert res["foreign"] == {
            "nodes": 2,
            "delay_us": {"p10": 8.0, "p50": 8.0},
            "doppler_hz": {"p10": 90.0, "p50": 90.0},
        }

    def test_adsb_lane_residuals_split_by_world(self, monkeypatch):
        monkeypatch.setattr(state, "node_world", lambda nid: "sim" if nid.startswith("s") else "real")
        nodes = ["s1", "r1", "r2"]
        sel = _selection(nodes, nodes, node_residuals={"s1": [0.1, 2.0], "r1": [-1.5, 30.0], "r2": [0.9, -18.0]})
        records = [
            _report_rec(sel, nodes, solve_key="mn-adsb-a1b2c3", adsb_hex="a1b2c3"),
            # A dark record's nodes are not this population, whatever world they are in.
            _report_rec(sel, nodes),
        ]

        res = solver_report._crosscheck(records)["window"]["residuals"]

        assert res["adsb_real"] == {
            "nodes": 2,
            "delay_us": {"p50": 0.9, "p90": 1.5, "p99": 1.5},
            "doppler_hz": {"p50": 18.0, "p90": 30.0, "p99": 30.0},
        }
        assert res["adsb_sim"]["nodes"] == 1

    def test_block_is_in_the_solver_stats_payload(self):
        state.mlat_solve_history.append(
            _report_rec(_selection(["s1", "s2", "s3"], ["s1", "s2", "s3"]), ["s1", "s2", "s3"])
        )

        out = solver_report._solver_window_stats(30.0)

        assert out["crosscheck"]["window"]["records"] == 1
        assert out["crosscheck"]["window"]["outcomes"] == {"agreed": 1}
