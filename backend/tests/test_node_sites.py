"""Tests for services/node_sites.py and the shared offset it produces.

The property under test is the one in the module docstring: receivers
configured at one set of coordinates are published at one point, because two
independent offsets around one house are two samples of it.  Everything else
here exists to show that this costs nothing to the fleet that is not
co-located — a node alone at its coordinates must key exactly as it did before
this module existed, or adopting it would re-fuzz everybody.
"""

import math
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select

from core import state
from core.nodes import Node, NodeClaim, NodeConfig
from services import node_sites as ns
from services import probation, publication
from services import public_location as pl
from services.geo import haversine_km
from services.node_pipeline import register_with_pipeline

_SALT = "test-salt-for-node-sites"

# The shipped list, before the autouse fixture below empties it.
_SHIPPED_NODE_FILES = ns._NODE_FILES

# One roof, two receivers, two illuminators. Invented coordinates: the real
# receive sites are private, and this repo is public.
_SITE_LAT, _SITE_LON = 34.0, -84.0


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setenv("NODE_FUZZ_MODE", "on")
    monkeypatch.setenv("NODE_FUZZ_SALT", _SALT)
    monkeypatch.delenv("NODE_FUZZ_MIN_KM", raising=False)
    monkeypatch.delenv("NODE_FUZZ_MAX_KM", raising=False)
    # Neither the runtime node files nor the database take part unless a test
    # asks: both are deployment state, and a test that read the real ones would
    # pass or fail on what happens to be installed.
    monkeypatch.setattr(ns, "_NODE_FILES", ())
    monkeypatch.setattr(ns, "_positions_from_db", dict)
    for switch in ("POLLED_RADAR_PROBATION_ENABLED", "DESKTOP_PROBATION_ENABLED"):
        monkeypatch.delenv(switch, raising=False)
    state.connected_nodes.clear()
    ns._reset_for_tests()
    pl._reset_for_tests()
    yield
    state.connected_nodes.clear()
    ns._reset_for_tests()
    pl._reset_for_tests()


def _connect(node_id: str, lat: float, lon: float) -> None:
    """A node that is there at the first start: nothing is remembered from before it."""
    state.connected_nodes[node_id] = {"config": {"node_id": node_id, "rx_lat": lat, "rx_lon": lon}}
    ns._reset_for_tests()
    pl._reset_for_tests()


def _claim(node_id: str, owner: str | None, *, verified: bool = True) -> None:
    """Record the node's owner, or that it has none."""
    with publication._sync_engine().begin() as conn:
        conn.execute(delete(NodeClaim).where(NodeClaim.node_id == node_id))
        if owner is not None:
            conn.execute(insert(NodeClaim).values(node_id=node_id, user_id=owner, verified=verified))


class TestSiteIdentity:
    def test_a_lone_node_keys_on_itself(self):
        _connect("solo", 34.0, -82.0)
        assert ns.site_identity("solo") == "solo"

    def test_co_located_nodes_key_on_the_lowest_id(self):
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        assert ns.site_identity("example-node-a") == "example-node-a"
        assert ns.site_identity("example-node-b") == "example-node-a"

    def test_a_third_node_joins_the_same_site(self):
        for node_id in ("example-node-a", "example-node-b", "example-node-c"):
            _connect(node_id, _SITE_LAT, _SITE_LON)
        identities = {ns.site_identity(n) for n in ("example-node-a", "example-node-b", "example-node-c")}
        assert identities == {"example-node-a"}

    def test_a_disconnected_site_mate_does_not_dissolve_the_site(self):
        """The map must not move a node because its neighbour dropped off.

        Positions are remembered rather than re-derived from who is connected:
        a site that existed only while both nodes held a socket open would
        re-fuzz the survivor on every disconnect, which is a second sample of
        the site handed out for free.
        """
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        assert ns.site_identity("example-node-b") == "example-node-a"

        del state.connected_nodes["example-node-a"]
        ns._expires_at = 0.0  # force the refresh a disconnect would eventually cause
        assert ns.site_identity("example-node-b") == "example-node-a"

    def test_a_node_with_no_known_position_keys_on_itself(self):
        assert ns.site_identity("never-seen") == "never-seen"

    def test_a_bad_position_is_not_a_site(self):
        """Two nodes with no usable coordinates must not become site-mates."""
        _connect("broken-a", None, None)
        _connect("broken-b", float("nan"), float("nan"))
        _connect("broken-c", 91.0, 0.0)
        _connect("broken-d", 91.0, 0.0)
        for node_id in ("broken-a", "broken-b", "broken-c", "broken-d"):
            assert ns.site_identity(node_id) == node_id

    def test_positions_differing_below_the_rounding_are_one_site(self):
        _connect("aa", _SITE_LAT, _SITE_LON)
        _connect("bb", _SITE_LAT + 1e-9, _SITE_LON - 1e-9)
        assert ns.site_identity("bb") == "aa"


class TestSharedOffset:
    def test_co_located_nodes_publish_the_same_point(self):
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        first = pl.public_latlon(_SITE_LAT, _SITE_LON, "example-node-a")
        second = pl.public_latlon(_SITE_LAT, _SITE_LON, "example-node-b")
        assert first == second

    def test_the_shared_point_is_still_displaced(self):
        """Sharing an offset must not mean sharing the true position."""
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        lat, lon = pl.public_latlon(_SITE_LAT, _SITE_LON, "example-node-b")
        assert haversine_km(_SITE_LAT, _SITE_LON, lat, lon) >= 0.4

    def test_the_centroid_attack_gains_nothing(self):
        """Three receivers at one site, one published point.

        With independent offsets the three points sit on three annuli that
        intersect in about an eighth of the donut, and their centroid alone
        lands within a few hundred metres of the truth.  Sharing the offset
        leaves the attacker one sample: the centroid of the published points is
        the published point, which is a whole displacement away from home.
        """
        for node_id in ("example-node-a", "example-node-b", "example-node-c"):
            _connect(node_id, _SITE_LAT, _SITE_LON)
        points = [
            pl.public_latlon(_SITE_LAT, _SITE_LON, n) for n in ("example-node-a", "example-node-b", "example-node-c")
        ]
        centroid_lat = sum(p[0] for p in points) / len(points)
        centroid_lon = sum(p[1] for p in points) / len(points)
        assert haversine_km(_SITE_LAT, _SITE_LON, centroid_lat, centroid_lon) >= 0.4

    def test_a_lone_node_is_not_re_fuzzed_by_this_module(self, monkeypatch):
        """The regression that would make this change expensive to deploy.

        A node alone at its coordinates must hash exactly what it hashed
        before sites existed — its own id — or shipping this file would
        displace the whole fleet a second time and hand out a second sample of
        every operator's address.
        """
        _connect("solo", 34.0, -82.0)
        with_sites = pl.public_offset_km("solo")

        monkeypatch.setattr(ns, "site_identity", lambda node_id: node_id)
        pl._reset_for_tests()
        assert pl.public_offset_km("solo") == with_sites

    def test_arc_and_trail_deltas_agree_with_the_shared_anchor(self):
        """Every published artefact of a site-mate moves by the site's offset.

        public_point_delta and translate_polygon take the node id, not the
        anchor, so a site-mate whose delta was computed from its own id would
        put its arc and its trail around a point its marker is not on.
        """
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        assert pl.public_point_delta(_SITE_LAT, "example-node-b") == pl.public_point_delta(_SITE_LAT, "example-node-a")
        vertices = [[_SITE_LAT, _SITE_LON], [_SITE_LAT + 0.1, _SITE_LON + 0.1]]
        assert pl.translate_polygon(vertices, "example-node-b") == pl.translate_polygon(vertices, "example-node-a")


class TestAudit:
    def test_a_shared_site_is_reported(self):
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        report = ns.colocation_report()
        assert report["shared_sites"] == {"example-node-a": ["example-node-a", "example-node-b"]}
        assert report["near_misses"] == []

    def test_a_near_miss_beyond_the_radius_is_reported_not_merged(self):
        """Two nodes just outside the merge radius, made visible.

        200 m apart could still be one site described twice, so the audit
        names them, but the module will not group them — at that distance it
        is at least as likely to be two houses.
        """
        _connect("roof-a", _SITE_LAT, _SITE_LON)
        _connect("roof-b", _SITE_LAT + 0.0018, _SITE_LON)  # ~200 m north
        report = ns.colocation_report()
        assert report["shared_sites"] == {}
        assert report["proximity_joins"] == []
        assert [entry["nodes"] for entry in report["near_misses"]] == [["roof-a", "roof-b"]]
        assert report["near_misses"][0]["km"] == pytest.approx(0.200, abs=0.005)
        assert ns.site_identity("roof-b") == "roof-b"

    def test_ordinary_neighbours_are_not_near_misses(self):
        _connect("house-a", _SITE_LAT, _SITE_LON)
        _connect("house-b", _SITE_LAT + 0.02, _SITE_LON)  # ~2.2 km north
        assert ns.colocation_report()["near_misses"] == []

    def test_the_radius_is_configurable_under_both_names(self, monkeypatch):
        _connect("roof-a", _SITE_LAT, _SITE_LON)
        _connect("roof-b", _SITE_LAT + 0.00027, _SITE_LON)  # ~30 m north
        monkeypatch.setenv("NODE_FUZZ_SITE_KM", "0.02")  # merge to 20 m, audit to 40 m
        ns._reset_for_tests()
        report = ns.colocation_report()
        assert report["proximity_joins"] == []
        assert [entry["nodes"] for entry in report["near_misses"]] == [["roof-a", "roof-b"]]
        assert ns.site_identity("roof-b") == "roof-b"

        monkeypatch.delenv("NODE_FUZZ_SITE_KM")
        monkeypatch.setenv("NODE_FUZZ_SITE_AUDIT_KM", "0.02")  # the older name still counts
        ns._reset_for_tests()
        assert ns.colocation_report()["proximity_joins"] == []

    def test_a_zero_radius_is_the_exact_rule_alone(self, monkeypatch):
        monkeypatch.setenv("NODE_FUZZ_SITE_KM", "0")
        _connect("roof-a", _SITE_LAT, _SITE_LON)
        _connect("roof-b", _SITE_LAT + 0.00027, _SITE_LON)
        _connect("roof-c", _SITE_LAT, _SITE_LON)
        assert ns.site_identity("roof-b") == "roof-b"
        assert ns.site_identity("roof-c") == "roof-a"
        assert ns.colocation_report()["near_misses"] == []

    def test_a_near_miss_says_it_is_beyond_the_radius(self, caplog):
        _connect("roof-a", _SITE_LAT, _SITE_LON)
        _connect("roof-b", _SITE_LAT + 0.0018, _SITE_LON)  # ~200 m north
        with caplog.at_level("WARNING"):
            assert ns.log_colocation_audit()["near_misses"][0]["reason"] == "different_owners"
            assert "verified owner" in caplog.text
            assert "Align" not in caplog.text
            for node_id in ("roof-a", "roof-b"):
                _claim(node_id, "owner-1")
            ns.invalidate()
            report = ns.log_colocation_audit()
        assert report["near_misses"][0]["reason"] == "beyond_radius"
        assert "outside the 150 m merge radius" in caplog.text

    def test_two_exact_sites_inside_the_radius_are_not_called_outside_it(self, caplog):
        """The live case: a pair at one set of coordinates, another pair 16 m away.

        Both pairs are exact-equality sites, whose anchors the proximity rule
        never merges, so they stay apart however close they are.  The warning
        used to call 16 m "outside the 150 m merge radius", which sent the
        operator to widen a radius that could not help.
        """
        m = 1.0 / 111_195.0
        _connect("radar-a", _SITE_LAT, _SITE_LON)
        _connect("radar-b", _SITE_LAT, _SITE_LON)
        _connect("radar-c", _SITE_LAT + 16 * m, _SITE_LON)
        _connect("radar-d", _SITE_LAT + 16 * m, _SITE_LON)
        for node_id in ("radar-a", "radar-b", "radar-c", "radar-d"):
            _claim(node_id, "owner-1")
        with caplog.at_level("WARNING"):
            report = ns.log_colocation_audit()
        assert ns.site_identity("radar-c") == "radar-c"
        assert {entry["reason"] for entry in report["near_misses"]} == {"both_exact_sites"}
        assert len(report["near_misses"]) == 4
        assert "outside the" not in caplog.text
        assert "inside the 150 m merge radius" in caplog.text
        assert "widening NODE_FUZZ_SITE_KM will not" in caplog.text

    def test_a_node_joined_to_a_nearer_site_says_so(self):
        """A lone node joins the nearest anchor, never another site's member.

        house-b sits between two sites, nearer house-a's; house-c is a lone
        node 120 m beyond house-b and 220 m from house-a, so it joins nobody
        and is 120 m — inside the radius — from a node at a different site.
        """
        m = 1.0 / 111_195.0
        _connect("house-a", _SITE_LAT, _SITE_LON)
        _connect("house-b", _SITE_LAT + 100 * m, _SITE_LON)
        _connect("house-c", _SITE_LAT + 220 * m, _SITE_LON)
        for node_id in ("house-a", "house-b", "house-c"):
            _claim(node_id, "owner-1")
        assert ns.site_identity("house-b") == "house-a"
        assert ns.site_identity("house-c") == "house-c"
        misses = {tuple(entry["nodes"]): entry["reason"] for entry in ns.colocation_report()["near_misses"]}
        assert misses[("house-b", "house-c")] == "joined_nearer_site"
        assert misses[("house-a", "house-c")] == "beyond_radius"

    def test_the_audit_logs_once_per_change(self, caplog):
        _connect("roof-a", _SITE_LAT, _SITE_LON)
        _connect("roof-b", _SITE_LAT + 0.00027, _SITE_LON)
        with caplog.at_level("INFO"):
            ns.log_colocation_audit()
            first = len([r for r in caplog.records if "is published from that site's position" in r.message])
            ns.log_colocation_audit()
            second = len([r for r in caplog.records if "is published from that site's position" in r.message])
        assert first == 1
        assert second == 1


class TestProximityJoin:
    """At a first start a lone receiver within the radius of a site joins it.

    The live fleet motivated this — a fourth receiver 56 m from three at one
    address, a receiver 16 m from a pair at another — so the distances below
    are those.  Invented coordinates, as everywhere in this file.
    """

    # Degrees of latitude for a given number of metres north.
    _M = 1.0 / 111_195.0

    def test_a_receiver_56_m_from_a_site_joins_it(self):
        for node_id in ("example-node-a", "example-node-b", "example-node-c"):
            _connect(node_id, _SITE_LAT, _SITE_LON)
        _connect("example-node-d", _SITE_LAT + 56 * self._M, _SITE_LON)
        assert ns.site_identity("example-node-d") == "example-node-a"
        report = ns.colocation_report()
        assert report["shared_sites"] == {
            "example-node-a": ["example-node-a", "example-node-b", "example-node-c", "example-node-d"]
        }
        assert [(j["node"], j["anchor"]) for j in report["proximity_joins"]] == [("example-node-d", "example-node-a")]
        assert report["proximity_joins"][0]["km"] == pytest.approx(0.056, abs=0.002)
        assert report["near_misses"] == []

    def test_a_receiver_16_m_from_a_pair_joins_it_even_with_a_lower_id(self):
        """Exact-equality sites are anchored first, whatever the ids say.

        The pair is published at one point whoever stands near it: a node with a
        lower id joins *it* and does not become its anchor.
        """
        _connect("radar-a", _SITE_LAT, _SITE_LON)
        _connect("radar-b", _SITE_LAT, _SITE_LON)
        pair_before = pl.public_latlon(_SITE_LAT, _SITE_LON, "radar-b")

        _connect("aaa-newcomer", _SITE_LAT + 16 * self._M, _SITE_LON)
        assert ns.site_identity("aaa-newcomer") == "radar-a"
        assert pl.public_latlon(_SITE_LAT, _SITE_LON, "radar-b") == pair_before

    def test_the_joined_node_is_published_at_the_site_point(self):
        """The whole point: one marker, and the receivers' true gap not on the wire.

        Sharing only the offset would publish the joiner 56 m from its
        site-mates — a second marker, and the exact baseline between the two
        receivers as the distance between them.
        """
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        own_lat = _SITE_LAT + 56 * self._M
        _connect("example-node-d", own_lat, _SITE_LON)
        assert pl.public_latlon(own_lat, _SITE_LON, "example-node-d") == pl.public_latlon(
            _SITE_LAT, _SITE_LON, "example-node-a"
        )

    def test_the_joined_node_lands_on_the_anchor_as_configured_not_as_rounded(self):
        """The anchor's published point comes from its raw configured value.

        Publishing the joiner from the 6-decimal equality key instead would,
        one time in a few hundred, straddle a 4-decimal rounding boundary the
        anchor does not and put the two markers 11 m apart.
        """
        anchor_lat, anchor_lon = _SITE_LAT + 0.00004999999, _SITE_LON + 0.00004999999
        _connect("example-node-a", anchor_lat, anchor_lon)
        _connect("example-node-b", anchor_lat, anchor_lon)
        own_lat = anchor_lat + 56 * self._M
        _connect("example-node-d", own_lat, anchor_lon)
        assert ns.site_position("example-node-d") == (anchor_lat, anchor_lon)
        assert pl.public_latlon(own_lat, anchor_lon, "example-node-d") == pl.public_latlon(
            anchor_lat, anchor_lon, "example-node-a"
        )

    def test_the_joined_nodes_artefacts_move_with_its_marker(self):
        """Arcs, trails and polygons of a joined node land around the site point.

        public_point_delta and translate_polygon carry the join's shift as
        well as the offset: a coverage polygon whose apex is the joiner's own
        receiver has to end up with its apex on the published site point, not
        56 m away from it.
        """
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        own_lat = _SITE_LAT + 56 * self._M
        _connect("example-node-d", own_lat, _SITE_LON)

        published = pl.public_latlon(own_lat, _SITE_LON, "example-node-d")
        dlat, dlon = pl.public_point_delta(own_lat, "example-node-d")
        assert (own_lat + dlat, _SITE_LON + dlon) == pytest.approx(published, abs=1e-4)

        apex = pl.translate_polygon([[own_lat, _SITE_LON], [own_lat + 0.1, _SITE_LON + 0.1]], "example-node-d")[0]
        assert tuple(apex) == pytest.approx(published, abs=1e-4)
        # The polygon is still rigid: both vertices moved by the same amount.
        moved = pl.translate_polygon([[own_lat, _SITE_LON], [own_lat + 0.1, _SITE_LON + 0.1]], "example-node-d")
        assert moved[1][0] - moved[0][0] == pytest.approx(0.1, abs=1e-9)
        assert moved[1][1] - moved[0][1] == pytest.approx(0.1, abs=1e-9)

    def test_the_declared_uncertainty_widens_for_the_whole_site(self):
        """One published point, one honest radius, for every member."""
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        assert pl.location_uncertainty_km("example-node-a") == pl.location_uncertainty_km()

        _connect("example-node-d", _SITE_LAT + 56 * self._M, _SITE_LON)
        widened = pl.location_uncertainty_km() + 0.15
        assert pl.location_uncertainty_km("example-node-d") == pytest.approx(widened)
        assert pl.location_uncertainty_km("example-node-a") == pytest.approx(widened)
        assert pl.location_uncertainty_km("example-node-b") == pytest.approx(widened)

    def test_two_lone_receivers_within_the_radius_become_one_site(self):
        _connect("roof-b", _SITE_LAT + 30 * self._M, _SITE_LON)
        _connect("roof-a", _SITE_LAT, _SITE_LON)
        assert ns.site_identity("roof-a") == "roof-a"
        assert ns.site_identity("roof-b") == "roof-a"
        assert pl.public_latlon(_SITE_LAT + 30 * self._M, _SITE_LON, "roof-b") == pl.public_latlon(
            _SITE_LAT, _SITE_LON, "roof-a"
        )

    def test_a_chain_of_near_neighbours_does_not_become_one_site(self):
        """Greedy, not transitive: every member is within the radius of ITS anchor.

        Four receivers 100 m apart in a line span 300 m.  Single-linkage would
        make them one site and publish a house 300 m away at its neighbour's
        point; this rule makes two sites of two.
        """
        for i, node_id in enumerate(("house-a", "house-b", "house-c", "house-d")):
            _connect(node_id, _SITE_LAT + 100 * i * self._M, _SITE_LON)
        assert ns.site_identity("house-a") == "house-a"
        assert ns.site_identity("house-b") == "house-a"
        assert ns.site_identity("house-c") == "house-c"
        assert ns.site_identity("house-d") == "house-c"
        # And the pair across the seam is the audit's remaining business.
        assert ns.colocation_report()["near_misses"][0]["nodes"] == ["house-b", "house-c"]

    def test_the_join_does_not_depend_on_connection_order(self):
        def build(order):
            state.connected_nodes.clear()
            for node_id in order:
                _connect(node_id, *positions[node_id])
            return {n: ns.site_identity(n) for n in positions}

        positions = {
            "n1": (_SITE_LAT, _SITE_LON),
            "n2": (_SITE_LAT + 40 * self._M, _SITE_LON),
            "n3": (_SITE_LAT + 120 * self._M, _SITE_LON),
            "n4": (_SITE_LAT, _SITE_LON),
        }
        first = build(["n1", "n2", "n3", "n4"])
        second = build(["n3", "n4", "n2", "n1"])
        assert first == second == {"n1": "n1", "n2": "n1", "n3": "n1", "n4": "n1"}

    def test_a_lone_receiver_joins_the_nearest_site(self):
        _connect("east-a", _SITE_LAT, _SITE_LON + 0.0020)
        _connect("east-b", _SITE_LAT, _SITE_LON + 0.0020)
        _connect("west-a", _SITE_LAT, _SITE_LON - 0.0020)
        _connect("west-b", _SITE_LAT, _SITE_LON - 0.0020)
        _connect("between", _SITE_LAT, _SITE_LON + 0.0006)  # ~130 m from east, ~240 m from west
        assert ns.site_identity("between") == "east-a"

    def test_a_lone_receiver_beyond_the_radius_keys_on_itself(self):
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        _connect("far", _SITE_LAT + 160 * self._M, _SITE_LON)
        assert ns.site_identity("far") == "far"
        assert ns.site_position("far") is None
        assert ns.site_shift_deg("far") == (0.0, 0.0)
        assert pl.location_uncertainty_km("far") == pl.location_uncertainty_km()

    def test_a_disconnected_anchor_does_not_move_the_joined_node(self):
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        own_lat = _SITE_LAT + 56 * self._M
        _connect("example-node-d", own_lat, _SITE_LON)
        before = pl.public_latlon(own_lat, _SITE_LON, "example-node-d")

        del state.connected_nodes["example-node-a"]
        del state.connected_nodes["example-node-b"]
        ns._expires_at = 0.0
        assert pl.public_latlon(own_lat, _SITE_LON, "example-node-d") == before


class TestSources:
    def test_a_file_defined_node_is_a_site(self, monkeypatch, tmp_path):
        """The synthetic fleet's nodes live in a runtime file, not in the database."""
        doc = tmp_path / "nodes_config.json"
        doc.write_text(
            '{"nodes": ['
            f'{{"node_id": "example-node-a", "rx_lat": {_SITE_LAT}, "rx_lon": {_SITE_LON}}},'
            f'{{"node_id": "example-node-b", "rx_lat": {_SITE_LAT}, "rx_lon": {_SITE_LON}}}'
            "]}",
            encoding="utf-8",
        )
        monkeypatch.setattr(ns, "_NODE_FILES", ("nodes_config.json",))
        monkeypatch.setattr(ns, "runtime_path", lambda name: tmp_path / name)
        ns._reset_for_tests()
        assert ns.site_identity("example-node-b") == "example-node-a"

    def test_the_retired_bridge_geometry_file_is_not_read(self, monkeypatch, tmp_path):
        """blah2_nodes.json described the deleted per-node bridge's receivers.

        Those radars now register under their own ids, so a leftover copy only
        adds ghosts of them a few metres from their successors — a near miss
        that no configuration change could ever clear.
        """
        (tmp_path / "blah2_nodes.json").write_text(
            f'{{"nodes": [{{"node_id": "example-node-a", "rx_lat": {_SITE_LAT}, "rx_lon": {_SITE_LON}}}]}}',
            encoding="utf-8",
        )
        monkeypatch.setattr(ns, "_NODE_FILES", _SHIPPED_NODE_FILES)
        monkeypatch.setattr(ns, "runtime_path", lambda name: tmp_path / name)
        ns._reset_for_tests()
        assert "blah2_nodes.json" not in ns._NODE_FILES
        assert ns._positions_from_files() == {}

    def test_a_failing_source_does_not_break_the_others(self, monkeypatch):
        def boom():
            raise RuntimeError("database is gone")

        monkeypatch.setattr(ns, "_positions_from_db", boom)
        _connect("example-node-a", _SITE_LAT, _SITE_LON)
        _connect("example-node-b", _SITE_LAT, _SITE_LON)
        assert ns.site_identity("example-node-b") == "example-node-a"

    def test_a_site_is_not_invented_from_a_missing_source(self, monkeypatch):
        def boom():
            raise RuntimeError("database is gone")

        monkeypatch.setattr(ns, "_positions_from_db", boom)
        assert ns.site_identity("solo") == "solo"

    def test_a_failed_database_read_is_retried_before_the_full_period(self, monkeypatch):
        """The last answer is served while the database is down, but only for seconds.

        A failed source used to hold the snapshot for the full 30 s, so a node
        moved onto a site meanwhile kept its old offset that long.
        """
        clock = [1000.0]
        answers = [
            {"example-node-a": (_SITE_LAT, _SITE_LON), "example-node-b": (_SITE_LAT + 0.02, _SITE_LON)},
            RuntimeError("database is locked"),
            {"example-node-a": (_SITE_LAT, _SITE_LON), "example-node-b": (_SITE_LAT, _SITE_LON)},
        ]

        def db():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(ns, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        monkeypatch.setattr(ns, "_positions_from_db", db)
        for node_id in ("example-node-a", "example-node-b"):
            _claim(node_id, "owner-1")
        assert ns.site_identity("example-node-b") == "example-node-b"

        clock[0] += 31.0
        assert ns.site_identity("example-node-b") == "example-node-b"

        clock[0] += 6.0
        assert ns.site_identity("example-node-b") == "example-node-a"

    def test_a_failed_active_config_read_is_retried_before_the_full_period(self, monkeypatch):
        """The previous map is served meanwhile, and the snapshot is not held for the full period."""
        clock = [1000.0]
        good = {"example-node-a": ns._ActiveConfig("WXYZ", 0.5, (None,) * len(ns.ARCHIVE_COLUMNS))}

        def boom():
            raise RuntimeError("database is locked")

        monkeypatch.setattr(ns, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        monkeypatch.setattr(ns, "_positions_from_db", lambda: {"example-node-a": (_SITE_LAT, _SITE_LON)})
        monkeypatch.setattr(ns, "_active_configs_from_db", lambda: good)
        assert ns.tx_and_cpi("example-node-a") == ("WXYZ", 0.5)

        monkeypatch.setattr(ns, "_active_configs_from_db", boom)
        clock[0] += 31.0
        assert ns.tx_and_cpi("example-node-a") == ("WXYZ", 0.5)

        monkeypatch.setattr(ns, "_active_configs_from_db", lambda: {})
        clock[0] += 6.0
        assert ns.tx_and_cpi("example-node-a") != ("WXYZ", 0.5)

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param('{"nodes": 5}', id="no_node_list"),
            pytest.param('{"nodes": [{"node_id": ["a"], "rx_lat": 34.0, "rx_lon": -84.0}]}', id="node_id_not_a_string"),
        ],
    )
    def test_a_malformed_node_file_keeps_the_full_period(self, monkeypatch, tmp_path, content):
        """A malformed file will not heal in seconds, so it is no reason to retry soon."""
        (tmp_path / "nodes_config.json").write_text(content, encoding="utf-8")
        clock = [1000.0]
        db_reads = []
        monkeypatch.setattr(ns, "_NODE_FILES", ("nodes_config.json",))
        monkeypatch.setattr(ns, "runtime_path", lambda name: tmp_path / name)
        monkeypatch.setattr(ns, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        monkeypatch.setattr(ns, "_positions_from_db", lambda: db_reads.append(clock[0]) or {})
        ns.site_identity("example-node-a")

        clock[0] += 6.0
        ns.site_identity("example-node-a")
        assert db_reads == [1000.0]


class _Fleet:
    """Nodes around one server that keeps running: where they stand, and what it publishes."""

    def __init__(self, monkeypatch, **metres_north: float):
        self.at: dict[str, tuple[float, float]] = {}
        self.graduated: set[str] = set()
        monkeypatch.setattr(probation, "_query", lambda system: (frozenset(self.graduated), {}))
        for node_id, metres in metres_north.items():
            self.move(node_id, metres)
        self.restart()

    def restart(self) -> None:
        ns._reset_for_tests()
        ns.keep_on_disk()

    def move(self, node_id: str, metres_north: float) -> None:
        self.at[node_id] = (_SITE_LAT + metres_north / 111_195.0, _SITE_LON)
        lat, lon = self.at[node_id]
        state.connected_nodes[node_id] = {"config": {"node_id": node_id, "rx_lat": lat, "rx_lon": lon}}

    def published(self) -> dict[str, tuple]:
        """Every node's point and uncertainty, once a change to any of it has been committed.

        Whatever the change was, the nodes under one key are published from one position."""
        probation.invalidate()
        publication.invalidate()
        placements = ns.snapshot().placements.values()
        assert len({(p.anchor, p.position) for p in placements}) == len({p.anchor for p in placements})
        return {n: (*pl.public_latlon(*place, n), pl.location_uncertainty_km(n)) for n, place in self.at.items()}

    def identities(self) -> dict[str, str]:
        return {node_id: ns.site_identity(node_id) for node_id in sorted(self.at)}


class TestRemembered:
    """A published point stays where it is for as long as its node does."""

    def test_the_sites_of_the_first_start_last(self, monkeypatch):
        """Strangers near each other, an exact pair, a chain and a node next to one on probation."""
        chain = {"ca": 4000, "cb": 4100, "cc": 4200}
        fleet = _Fleet(monkeypatch, aa=0, ab=100, ba=2000, bb=2000, **chain, bla0a1b2c3d=6000, ret1a2b3c4d=6060)
        _claim("aa", "owner-1")
        _claim("ab", "owner-2")
        published = fleet.published()
        assert fleet.identities() == {
            **{"aa": "aa", "ab": "aa", "ba": "ba", "bb": "ba", "ca": "ca", "cb": "ca", "cc": "cc"},
            **{"bla0a1b2c3d": "bla0a1b2c3d", "ret1a2b3c4d": "bla0a1b2c3d"},
        }
        assert [published[n][2] for n in ("aa", "ab", "ba", "ret1a2b3c4d")] == [1.15, 1.15, 1.0, 1.15]

        fleet.restart()
        assert fleet.published() == published
        for node_id, owner in {"aa": None, "ab": "owner-3", "cb": "owner-4", "cc": "owner-4"}.items():
            _claim(node_id, owner)
        assert fleet.published() == published
        fleet.restart()
        assert fleet.published() == published

        fleet.move("bla0a1b2c3d", 8000)
        fleet.graduated = {"bla0a1b2c3d"}
        assert fleet.published()["ret1a2b3c4d"] == published["ret1a2b3c4d"]
        assert fleet.identities()["bla0a1b2c3d"] == "bla0a1b2c3d#1"

    def test_a_node_keeps_its_key_for_a_correction_and_takes_the_next_one_elsewhere(self, monkeypatch):
        """The first of two receivers at one site moves, is corrected, comes back and changes hands."""
        fleet = _Fleet(monkeypatch, mm=0)
        _claim("mm", "owner-1")
        _claim("nn", "owner-1")
        fleet.move("nn", 60)
        first = fleet.published()
        assert fleet.identities() == {"mm": "mm", "nn": "mm"}
        steps = [
            (5000, "owner-1", "mm#1"),
            (5400, "owner-1", "mm#1"),  # a correction
            (5600, "owner-1", "mm#2"),  # near the last place under the key, too far from the first
            (0, "owner-1", "mm"),
            (400, "owner-1", "mm#3"),  # as near as a correction, with the other one still there
            (420, "owner-2", "mm#4"),
            (100, "owner-2", "mm#4"),
            (0, "owner-2", "mm#4"),  # the earlier owner's place is a place like any other
            (5000, "owner-1", "mm#1"),
            (0, "owner-1", "mm"),
            (9000, None, "mm#5"),
            (14000, None, "mm#6"),
            (14400, "owner-1", "mm#6"),
            (9300, "owner-2", "mm#7"),  # 9000 is the first owner's since, who came after it
            (20000, "assigned", "mm#8"),
            (20300, "owner-1", "mm#9"),  # 20000 is the assigned owner's
        ]
        for metres, owner, key in steps:
            before = fleet.at["mm"]
            _claim("mm", owner, verified=owner != "assigned")
            fleet.published()
            fleet.move("mm", metres)
            now = fleet.published()
            assert (now["nn"], fleet.identities()["mm"]) == (first["nn"], key), metres
            assert (now["mm"] == first["mm"]) == (key == "mm")
            # A reader that still has the node where it was gives the point it has now.
            assert pl.public_latlon(*before, "mm") == now["mm"][:2]
            assert pl.translate_polygon([before], "mm", *before)[0] == pytest.approx(now["mm"][:2], abs=1e-4)

    def test_nothing_another_node_does_changes_a_point(self, monkeypatch):
        """A site of the first start, a lone node, and everything that can happen around them."""
        fleet = _Fleet(monkeypatch, ma=0, mc=0, mb=100, bla0a1b2c3d=-100, mm=3000)
        fleet.graduated = {"bla0a1b2c3d"}
        _claim("mm", "owner-1")
        published = fleet.published()
        stay = {node_id: published[node_id] for node_id in ("ma", "mc", "mm")}
        assert [point[2] for point in stay.values()] == [1.15, 1.15, 1.0]
        _claim("aa", "owner-2")
        steps = [
            *((fleet.move, "aa", metres) for metres in (3400, 3140, 3060, 3000, 2940, 60, 0, 5000)),
            (fleet.move, "ab", 3000),  # never placed before, at the lone node's own coordinates
            (_claim, "mb", "owner-3"),
            (fleet.move, "mb", 5000),
            (_claim, "mb", None),
            (fleet.graduated.discard, "bla0a1b2c3d"),
            (fleet.graduated.add, "bla0a1b2c3d"),
            (state.connected_nodes.pop, "bla0a1b2c3d"),
            (fleet.move, "", 3000),  # an entry with no id
            (fleet.restart,),
        ]
        for step, *args in steps:
            step(*args)
            now = fleet.published()
            assert {node_id: now[node_id] for node_id in stay} == stay, (step, args)
            assert fleet.identities()["aa"].split("#")[0] == "aa"
        assert now["ab"] == stay["mm"]
        assert now["bla0a1b2c3d"] == published["bla0a1b2c3d"]

    @pytest.mark.parametrize("how", ["registers", "moves", "claimed"])
    def test_a_second_node_of_one_verified_owner_joins_the_first(self, monkeypatch, how):
        fleet = _Fleet(monkeypatch, mm=0)
        _claim("mm", "owner-1")
        first = fleet.published()["mm"]
        if how != "claimed":
            _claim("aa", "owner-1")
        if how == "moves":
            fleet.move("aa", 5000)
            assert fleet.published()["aa"][:2] != first[:2]
        fleet.move("aa", 60)
        if how == "claimed":
            assert fleet.published()["aa"][:2] != first[:2]
            _claim("aa", "owner-1", verified=False)
            assert fleet.published()["aa"][:2] != first[:2]
            _claim("aa", "owner-1")
        assert fleet.published() == {"mm": first, "aa": (*first[:2], 1.15)}
        fleet.restart()
        assert fleet.published() == {"mm": first, "aa": (*first[:2], 1.15)}

    def test_a_node_on_probation_joins_nobody_and_nobody_joins_it(self, monkeypatch):
        fleet = _Fleet(monkeypatch, ret1a2b3c4d=0)
        for node_id in ("ret1a2b3c4d", "ret2b3c4d5e", "bla0a1b2c3d"):
            _claim(node_id, "owner-1")
        alone = fleet.published()["ret1a2b3c4d"]
        for metres in (90, 0, 90):
            fleet.move("bla0a1b2c3d", metres)
            assert fleet.published()["ret1a2b3c4d"] == alone
            assert fleet.identities() == {"bla0a1b2c3d": "bla0a1b2c3d", "ret1a2b3c4d": "ret1a2b3c4d"}
        fleet.move("ret2b3c4d5e", 200)  # near the one on probation only
        assert fleet.published()["ret1a2b3c4d"] == alone
        assert fleet.identities()["ret2b3c4d5e"] == "ret2b3c4d5e"

        fleet.graduated = {"bla0a1b2c3d"}
        joined = fleet.published()
        assert joined["ret1a2b3c4d"] == alone
        assert joined["bla0a1b2c3d"] == (*alone[:2], 1.15)
        # A read that fails says nothing about who is on probation, so the sites stay.
        monkeypatch.setattr(probation, "_query", lambda system: 1 / 0)
        assert fleet.published() == joined

    async def test_a_node_that_sends_a_new_position_is_placed_there_at_once(self, node_session, registered_node):
        _, node_id = registered_node
        node = await node_session.get(Node, node_id)
        config = (await node_session.scalars(select(NodeConfig).where(NodeConfig.node_id == node_id))).one()
        _connect("mm", config.rx_lat, config.rx_lon + 1.0)
        for owned in (node_id, "mm"):
            _claim(owned, "owner-1")
        assert ns.site_identity(node_id) == node_id

        config.rx_lat, config.rx_lon = config.rx_lat + 60 / 111_195.0, config.rx_lon + 1.0
        await node_session.flush()
        await register_with_pipeline(node_session, node)
        assert ns.site_identity(node_id) == "mm"

    def test_nobody_is_placed_by_one_that_arrives_while_the_trust_read_fails(self, monkeypatch):
        fleet = _Fleet(monkeypatch, ret1a2b3c4d=0, ret0a1b2c3d=2060, bla0a1b2c3d=2000)
        fleet.published()
        read = probation._query
        monkeypatch.setattr(probation, "_query", lambda system: 1 / 0)
        fleet.move("bla1a2b3c4d", 900)
        fleet.move("ret2b3c4d5e", 900)
        fleet.move("ret9f8e7d6c", 2000)  # where one on probation has been all along
        served = fleet.published()
        monkeypatch.setattr(probation, "_query", read)
        assert fleet.published() == served


class TestDesktops:
    """A desktop is on probation until it is approved, and is placed as any node that comes later."""

    def test_one_on_probation_is_at_no_site_from_the_first_start(self, monkeypatch):
        fleet = _Fleet(monkeypatch, ret1a2b3c4d=0)
        alone = fleet.published()["ret1a2b3c4d"]
        for node_id in ("ret1a2b3c4d", "dsk1a2b3c4d"):
            _claim(node_id, "owner-1")
        fleet.move("dsk1a2b3c4d", 60)
        ns._PLACEMENTS_FILE.unlink()
        fleet.restart()
        assert fleet.published()["ret1a2b3c4d"] == alone
        assert fleet.identities() == {"dsk1a2b3c4d": "dsk1a2b3c4d", "ret1a2b3c4d": "ret1a2b3c4d"}

        fleet.graduated = {"dsk1a2b3c4d"}
        assert fleet.published() == {"ret1a2b3c4d": alone, "dsk1a2b3c4d": (*alone[:2], 1.15)}
        state.connected_nodes.pop("dsk1a2b3c4d")  # its position is only remembered from here on
        fleet.graduated = set()
        assert fleet.published()["ret1a2b3c4d"] == alone
        assert fleet.identities()["dsk1a2b3c4d"] == "dsk1a2b3c4d"

    def test_an_approved_one_joins_its_owners_nodes_and_the_fleet_stays_where_it_was(self, monkeypatch):
        fleet = _Fleet(monkeypatch, ret1a2b3c4d=0, ret2b3c4d5e=56)
        fixed = fleet.published()
        minted = {"dsk0000000a": 56, "dsk0000000b": -60, "bla0000000c": -60}
        for node_id, metres in {**minted, "dsk0000000d": 30}.items():
            fleet.move(node_id, metres)
            _claim(node_id, "owner-2" if node_id == "dsk0000000d" else "owner-1")
        _claim("ret1a2b3c4d", "owner-1")
        fleet.graduated = {*minted, "dsk0000000d"}
        published = fleet.published()
        assert {node_id: published[node_id] for node_id in fixed} == fixed
        assert fleet.identities() == {
            **dict.fromkeys((*fixed, *minted), "ret1a2b3c4d"),
            "dsk0000000d": "dsk0000000d",  # another owner's, nearer than any of them
        }

    def test_a_failed_trust_read_leaves_the_sites_as_they_were(self, monkeypatch):
        fleet = _Fleet(monkeypatch, ret1a2b3c4d=0, dsk1a2b3c4d=60)
        for node_id in fleet.at:
            _claim(node_id, "owner-1")
        fleet.graduated = {"dsk1a2b3c4d"}
        joined = fleet.published()
        assert fleet.identities()["dsk1a2b3c4d"] == "ret1a2b3c4d"
        monkeypatch.setattr(probation, "_query", lambda system: 1 / 0)
        assert fleet.published() == joined
        assert ns._expires_at <= time.monotonic() + ns._ERROR_RETRY_S


def test_km_between_is_the_real_distance():
    """The audit's distance is geographic, not a degree difference."""
    gap = ns._km_between((_SITE_LAT, _SITE_LON), (_SITE_LAT + 0.01, _SITE_LON))
    assert gap == pytest.approx(1.11, abs=0.02)
    assert not math.isnan(gap)
