"""Dark solves that use a coarse-resolution node need enough fine nodes.

A node sampling below 2 MHz (an FM illuminator at 500 kHz) has range bins
several times wider than the VHF nodes'.  The solver already down-weights its
delay; this gate withholds the dark solves where that leaves too little
geometry (two fine nodes plus a coarse one).  See COARSE_NODE_MIN_FINE_NODES.
"""

import time

from core import state
from services.tasks import solver as solver_mod

VHF = {"fs_hz": 2_000_000.0}
FM = {"fs_hz": 500_000.0}
CFGS = {"v1": VHF, "v2": VHF, "v3": VHF, "fm": FM}


class TestCoarseNodeWithheld:
    def test_coarse_node_with_two_fine_is_withheld(self):
        assert solver_mod.coarse_node_withheld(["v1", "v2", "fm"], CFGS, 3)

    def test_coarse_node_with_three_fine_is_kept(self):
        assert not solver_mod.coarse_node_withheld(["v1", "v2", "v3", "fm"], CFGS, 3)

    def test_all_fine_is_never_withheld(self):
        assert not solver_mod.coarse_node_withheld(["v1", "v2"], CFGS, 3)

    def test_legacy_fs_key_and_unknown_rate(self):
        cfgs = {"a": {"Fs": 500_000}, "b": {}, "c": {"fs_hz": None}}
        assert solver_mod.coarse_node_withheld(["a", "b", "c"], cfgs, 3)
        assert not solver_mod.coarse_node_withheld(["a", "b", "c"], cfgs, 2)

    def test_zero_disables(self):
        assert not solver_mod.coarse_node_withheld(["v1", "fm"], CFGS, 0)


def _solve_fn(nodes):
    def fn(s_in, cfgs):
        return {
            "success": True,
            "lat": 34.8,
            "lon": -82.3,
            "alt_m": 1500.0,
            "timestamp_ms": int(time.time() * 1000),
            "vel_east": 50.0,
            "vel_north": 0.0,
            "rms_delay": 0.1,
            "rms_doppler": 1.0,
            "n_nodes": len(nodes),
            "contributing_node_ids": list(nodes),
        }

    return fn


class TestSolverGate:
    def setup_method(self):
        state._reset_for_tests()
        solver_mod._reset_for_tests()

    def teardown_method(self):
        solver_mod._reset_for_tests()

    def _run(self, nodes, **extra):
        s_in = {"n_nodes": len(nodes), "initial_guess": {"lat": 34.8, "lon": -82.3, "alt_km": 1.5}, **extra}
        return solver_mod._process_solver_item((s_in, CFGS, time.time()), _solve_fn(nodes))

    def test_dark_three_node_with_fm_is_rejected(self):
        assert self._run(["v1", "v2", "fm"]) is None
        assert state.solver_fail_coarse_node == 1
        assert state.solver_failures == 1
        assert state.mlat_solve_history[-1]["outcome"] == "rejected_coarse_node"

    def test_dark_four_node_with_fm_is_published(self):
        result = self._run(["v1", "v2", "v3", "fm"])
        assert result is not None and result["success"]
        assert state.solver_fail_coarse_node == 0

    def test_dark_three_vhf_is_published(self):
        assert self._run(["v1", "v2", "v3"]) is not None
        assert state.solver_fail_coarse_node == 0

    def test_adsb_anchored_three_node_with_fm_is_published(self):
        assert self._run(["v1", "v2", "fm"], adsb_hex="a1b2c3") is not None
        assert state.solver_fail_coarse_node == 0
