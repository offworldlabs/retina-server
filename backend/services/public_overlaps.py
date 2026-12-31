"""The overlap zones of the published fleet, built from the points its nodes are published at.

The associator's own zones (core.state.node_associator) are built from where the
receivers stand and pair the detections. The two association routes
(routes/analytics.py) describe those to internal access alone. Every other caller
is given the zones built here: the same grid and gates, with each receiver at its
published point (services/public_location.py) and with the transmitter, range and
beam its node declares. A beam left undeclared is broadside to the baseline from
the published point. What a node has been observed to cover takes no part.

The analytics refresh calls ``rebuild`` on its own thread. A pair's grid is
computed again only when the published point or the declared geometry of one of
its nodes has changed, and only its summary is kept. A pair whose grid cannot be
computed is logged and left out until one of its nodes changes.
"""

import logging
from collections.abc import Iterable
from dataclasses import replace
from itertools import combinations

from retina_analytics.association import NodeGeometry, compute_overlap_zone

from core import state
from services.geo import resolve_beam_azimuth_deg
from services.node_config import position_status
from services.public_location import public_latlon

logger = logging.getLogger(__name__)

# node_id -> the geometry its zones were built with, and the zones by their two
# node ids. Replaced whole, together, by each rebuild; the routes read the zones
# from other threads.
_geometries: dict[str, NodeGeometry] = {}
_zones: dict[tuple[str, str], dict] = {}


def _reset_for_tests() -> None:
    """Forget every zone.  Tests only."""
    global _geometries, _zones
    _geometries, _zones = {}, {}


def zones() -> list[dict]:
    """Every pair of the last rebuild, as InterNodeAssociator.get_overlap_summary describes one."""
    return list(_zones.values())


def rebuild(node_ids: Iterable[str]) -> int:
    """Hold the zones of every pair among `node_ids`, and no other. Returns how many grids it computed."""
    global _geometries, _zones
    geometries = {node_id: geo for node_id in node_ids if (geo := _published_geometry(node_id)) is not None}
    changed = {node_id for node_id, geo in geometries.items() if geo != _geometries.get(node_id)}
    built, computed = {}, 0
    for pair in combinations(geometries, 2):
        a, b = sorted(pair)
        if a in changed or b in changed:
            computed += 1
            try:
                built[a, b] = _summary(geometries[a], geometries[b])
            except Exception:
                logger.exception("No overlap zone for %s and %s", a, b)
        elif (a, b) in _zones:
            built[a, b] = _zones[a, b]
    _geometries, _zones = geometries, built
    return computed


def _published_geometry(node_id: str) -> NodeGeometry | None:
    """The associator's geometry of a node, moved to its published point. None for one it cannot place."""
    associator = state.node_associator
    geo, config = associator.node_geometries.get(node_id), associator.node_configs.get(node_id)
    if geo is None or config is None or position_status(config) != "positioned":
        return None
    rx_lat, rx_lon = public_latlon(geo.rx_lat, geo.rx_lon, node_id)
    return replace(
        geo,
        rx_lat=rx_lat,
        rx_lon=rx_lon,
        beam_azimuth_deg=resolve_beam_azimuth_deg(config, rx_lat, rx_lon, geo.tx_lat, geo.tx_lon),
        coverage_limit=None,
        fov=None,
    )


def _summary(geo_a: NodeGeometry, geo_b: NodeGeometry) -> dict:
    associator = state.node_associator
    zone = compute_overlap_zone(
        geo_a,
        geo_b,
        grid_step_km=associator.grid_step_km,
        altitudes_km=associator.altitudes_km,
        delay_gate_us=associator.delay_gate_us,
        doppler_gate_hz=associator.doppler_gate_hz,
    )
    return {
        "node_a": geo_a.node_id,
        "node_b": geo_b.node_id,
        "grid_points": len(zone.grid_points),
        "delay_gate_us": zone.delay_gate_us,
        "doppler_gate_hz": zone.doppler_gate_hz,
        "has_overlap": bool(zone.grid_points),
    }
