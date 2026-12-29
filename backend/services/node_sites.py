"""Which nodes sit at one receive site, so the fuzz can move them as one.

Two receivers can share an address: one roof, one operator, two illuminators,
configured at the same coordinates on purpose.  Fuzzing them independently
publishes two points drawn from the same true position, and two samples are
worth far more to an attacker than one.  Each published point says "the
receiver is somewhere in this annulus", and the annuli intersect:

===============  ======================================================
co-located       region consistent with EVERY published point, at the
receivers        shipped [0.5, 1.0] km donut
===============  ======================================================
1                2.36 km²  — the whole donut, which is the privacy on offer
2                0.69 km²
3                0.29 km²
===============  ======================================================

Three receivers at one house therefore give up about eight ninths of what the
fuzz buys, and the centroid of the three published points alone lands within
~380 m of the truth.  So co-located nodes share a single offset: they are
published at coincident coordinates, an attacker sees one sample, and the
annulus stays the annulus.

**Two rules decide a site, in this order.**

1. *Exact equality of the configured position.*  A second receiver registered
   with an existing site's coordinates carries the same number, at 6 decimals,
   and the group keys on its anchor, the first of its nodes in the order below.
   These groups are formed first and their anchors are frozen: nothing in the
   second rule can re-anchor one, so a site that is already published at one
   point keeps that point.

2. *Proximity to an existing anchor, within NODE_FUZZ_SITE_KM.*  Sites are
   entered, not measured, and in practice two receivers on one roof are often
   two independently typed fixes a few tens of metres apart.  The fleet has
   produced exactly that: a fourth receiver 56 m from three at one address,
   and a receiver 16 m from a pair at another, each publishing a second sample
   of a site the first rule had already protected.  So a node that is alone at
   its coordinates joins the nearest existing anchor within the radius, and is
   published *at the anchor's position* plus the anchor's offset — not at its
   own position plus a shared offset, which would publish the true baseline
   between the two receivers as the gap between their markers.

**Why the second rule is safe to apply.**  The objection to proximity grouping
was that a node's offset would come to depend on its neighbours, so a
neighbour connecting or disconnecting could move a node that did not move.
Two properties close that off.  Positions are remembered while a node is
offline (``_positions``), so a disconnect changes nothing.  And the join is a
deterministic greedy pass over the nodes in a fixed order, not a transitive
closure: every member is within the radius of its own anchor, a chain of
near neighbours cannot pull a whole street into one site, and the result does
not depend on connection order.  What remains is the case the exact rule
always had — a newcomer earlier in the order at an existing site becomes its
anchor — and that is a one-off re-fuzz of a site that was going to publish a
second sample anyway.

**Who takes part, and in what order.**  A node on probation
(services/probation.py) is not published and is at no site: its position is left
out, and forgotten at the next refresh if it was remembered.  The order is by
id, with the nodes whose id the server mints (``MINTED_SYSTEMS`` in
core/node_ids.py) after all the others.  The others are placed first, by both
rules, as if there were no minted node; the minted ones then join the sites that
are there, or form their own by the same two rules.  So a minted node anchors
only a site that has no other kind of node in it, and the published point of
every other node stays still when a minted one is approved, moves or leaves.  A
group of minted nodes at one set of coordinates is not frozen towards a node of
another kind that is alone at its own: the group joins that node.

**What a lone node keeps.**  A node with no anchor within the radius keys on
its own id and its own position, exactly as it did before this module existed.
Adopting either rule re-fuzzes nobody except the nodes it is for.

**What sharing gives up.**  Nodes at one site are published at one point, so
the map cannot distinguish them there, and a true separation up to the merge
radius is not represented.  The declared ``location_uncertainty_km`` for a
site with a joined member is widened by the radius so the disc stays honest.
Their separation was never the interesting fact; publishing it independently
was what leaked the site.

**What is still only audited.**  Two nodes closer than twice the radius that
did not merge are reported by ``colocation_report()`` and logged, so the
residual case surfaces as a warning an operator can fix.  Each report says
which of three reasons kept the pair apart, because only one of them is about
distance:

* ``beyond_radius`` — they sit outside the radius.  Aligning the two
  configurations or widening NODE_FUZZ_SITE_KM groups them.
* ``both_exact_sites`` — each is already an exact-equality site, and the first
  rule's groups are frozen, so two of them are never merged however close
  they are.  Widening the radius changes nothing; aligning the configurations
  does.
* ``joined_nearer_site`` — one of them was joined to a different anchor,
  nearer to it, and joins are made to anchors, not to members.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import NamedTuple

from config.constants import node_fuzz_site_km
from core import state
from core.node_ids import MINTED_SYSTEMS, system_of
from core.runtime_config import runtime_path
from services.geo import KM_PER_DEG_LAT, haversine_km

logger = logging.getLogger(__name__)

# How long a position snapshot is reused.  Node geometry changes at human speed
# — a registration, or an operator editing a config file — and the alternative
# is a database round trip and two file reads per published coordinate.
_TTL_S = 30.0

# After a failed refresh, retry sooner than the full TTL.  A refresh fails when
# it raises outright or when any one position source, or the active config
# read, raises (the database, typically); the other reads still apply in the
# second case.  A failure means the snapshot is older than it should be, not
# that it is wrong, so the served answer stays the last good one either way: a
# failed source keeps its previous positions, a failed active config read its
# previous map, and when it cannot be read who is on probation the whole site
# map stays.  A runtime file that cannot be read, or that parses but holds
# no node list (a document that is not an object, or a "nodes" that is neither
# a list nor null), is skipped inside its source and does not count, since it
# will not heal in seconds.
_ERROR_RETRY_S = 5.0

# Coordinates are compared at 6 decimals, about 0.11 m.  This is canonical
# formatting rather than a tolerance: two configurations of the same site carry
# the same number, and 6 decimals is the precision the wire contract and the
# config files already use.  Only the comparison is rounded — the position a
# joined node is published from is the anchor's value as configured, so it
# goes through the same arithmetic as the anchor's own published point and
# lands on the identical coordinate.
_SITE_DECIMALS = 6

# The runtime files that define nodes this deployment did not register: the
# synthetic fleet's config.  The blah2 bridge's geometry list used to be read
# here too, but the bridge is gone (its two receivers now register through the
# v1 API under their own ids), so a leftover copy on disk only described nodes
# that no longer exist, and its stale positions sat 16 m from their successors
# as a permanent near miss.
_NODE_FILES = ("nodes_config.json",)

# A node's hardware as its active config row stores it, one archive column per
# node_configs column of the same name.
_HARDWARE_COLUMNS = (
    "sdr_model",
    "gain_reduction_ref_db",
    "gain_reduction_surv_db",
    "lna_state",
    "antenna_model",
    "antenna_gain_dbi",
    "antenna_polarisation",
    "feedline_loss_db",
    "local_adsb_receiver",
    "notch_dab",
    "notch_rf",
)
# The archive columns archive_columns answers, in services/parquet_writer.SCHEMA's
# order: the matched tower's EIRP, then the hardware.
ARCHIVE_COLUMNS = ("tx_eirp_dbm", *_HARDWARE_COLUMNS)
_NO_ARCHIVE = (None,) * len(ARCHIVE_COLUMNS)


class _ActiveConfig(NamedTuple):
    """What the archive takes from a node's active config, as one refresh read it."""

    tx_callsign: str | None
    cpi_s: float | None
    # ARCHIVE_COLUMNS' values, in that order.
    archive: tuple


_lock = threading.Lock()
# node_id -> (lat, lon) as configured, last known, of every node that is not on
# probation.  Nothing else takes a position out: a node that goes offline must
# not dissolve the site it shares, or its site-mate would move on the map every
# time it disconnected.  Bounded by the number of nodes this process has ever
# seen.
_positions: dict[str, tuple[float, float]] = {}
# node_id -> the id its offset is keyed on.  Rebuilt whenever _positions is.
_identities: dict[str, str] = {}
# node_id -> the anchor's position, for nodes joined by proximity only.  A node
# absent here is published from its own coordinates.
_anchor_positions: dict[str, tuple[float, float]] = {}
# Anchor ids of sites with at least one proximity-joined member.
_snapped_sites: frozenset[str] = frozenset()
# node_id -> what the archive takes from its active config.  Replaced whole by
# each good read, unlike _positions: a retired node has nothing left to say here.
_active: dict[str, _ActiveConfig] = {}
_expires_at: float = 0.0


def _reset_for_tests() -> None:
    """Drop the snapshot.  Tests only."""
    global _expires_at, _positions, _identities, _anchor_positions, _snapped_sites, _active
    with _lock:
        _positions = {}
        _identities = {}
        _anchor_positions = {}
        _snapped_sites = frozenset()
        _active = {}
        _expires_at = 0.0


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _site_of(lat, lon) -> tuple[float, float] | None:
    """A usable configured position, or None."""
    if not _is_num(lat) or not _is_num(lon):
        return None
    return (float(lat), float(lon))


def _site_key(position: tuple[float, float]) -> tuple[float, float]:
    """The equality key for a position: the same site carries the same number."""
    return (round(position[0], _SITE_DECIMALS), round(position[1], _SITE_DECIMALS))


def _positions_from_live() -> dict[str, tuple[float, float]]:
    with state.connected_nodes_lock:
        snapshot = list(state.connected_nodes.items())
    out = {}
    for node_id, info in snapshot:
        cfg = (info or {}).get("config") or {}
        site = _site_of(cfg.get("rx_lat"), cfg.get("rx_lon"))
        if site is not None:
            out[node_id] = site
    return out


def _positions_from_files() -> dict[str, tuple[float, float]]:
    """Nodes defined by a runtime file rather than by registration.

    The synthetic fleet's nodes never reach the database, so a site
    shared between two of them — which is the case this module exists for — is
    invisible without reading the files.
    """
    out = {}
    for name in _NODE_FILES:
        path = runtime_path(name)
        try:
            if not path.exists():
                continue
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.exception("node_sites: could not read %s", path)
            continue
        # Valid JSON in the wrong shape is skipped like an unreadable file: it
        # is an operator's edit, and raising would mark the source as failed.
        nodes = doc.get("nodes") if isinstance(doc, dict) else None
        if not isinstance(doc, dict) or not isinstance(nodes, (list, type(None))):
            logger.error("node_sites: %s holds no node list", path)
            continue
        for entry in nodes or []:
            if not isinstance(entry, dict):
                continue
            node_id = entry.get("node_id")
            site = _site_of(entry.get("rx_lat"), entry.get("rx_lon"))
            # An id that is not a string is skipped like a non-object entry.  A
            # list would raise here and fail the whole source; a number would
            # sort against the string ids in _cluster and fail every refresh.
            if isinstance(node_id, str) and node_id and site is not None:
                out[node_id] = site
    return out


def _positions_from_db() -> dict[str, tuple[float, float]]:
    """The current configuration of every registered node.

    Imported inside the function and driven by the same synchronous-engine
    pattern services/publication.py documents: the callers are executor threads
    and route handlers, neither of which can await, and the module must import
    cleanly in a process with no database at all.
    """
    from sqlalchemy import select

    from core.nodes import NodeConfig
    from services.publication import _sync_engine

    with _sync_engine().connect() as conn:
        rows = conn.execute(
            select(NodeConfig.node_id, NodeConfig.rx_lat, NodeConfig.rx_lon).where(NodeConfig.superseded_at.is_(None))
        )
        out = {}
        for node_id, lat, lon in rows:
            site = _site_of(lat, lon)
            if node_id and site is not None:
                out[node_id] = site
        return out


def _active_configs_from_db() -> dict[str, _ActiveConfig]:
    """Every registered node's illuminator, CPI, matched tower EIRP and hardware.

    Read here because none is on the live config: that is built from
    _WIRE_FIELDS (services/node_pipeline.py), it is what the detection mirror
    sends, and adding to it would change the hash and re-register the node on
    the receiving side.  Driven as _positions_from_db is, for the same reasons.

    The tower's EIRP counts only from a match that came out "matched": a tower
    found on another frequency, or none at all, is not known to be the
    illuminator.
    """
    from sqlalchemy import select

    from core.nodes import NodeConfig
    from services.publication import _sync_engine

    hardware = [getattr(NodeConfig, column) for column in _HARDWARE_COLUMNS]
    with _sync_engine().connect() as conn:
        rows = conn.execute(
            select(
                NodeConfig.node_id,
                NodeConfig.tx_callsign,
                NodeConfig.cpi_s,
                NodeConfig.tower_eirp_dbm,
                NodeConfig.tower_match_status,
                *hardware,
            ).where(NodeConfig.superseded_at.is_(None))
        )
        return {
            node_id: _ActiveConfig(tx_callsign, cpi_s, (eirp if status == "matched" else None, *values))
            for node_id, tx_callsign, cpi_s, eirp, status, *values in rows
        }


def _km_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    return haversine_km(a[0], a[1], b[0], b[1])


def _is_minted(node_id: str) -> bool:
    return system_of(node_id) in MINTED_SYSTEMS


def _on_probation(node_id: str) -> bool | None:
    """probation.standing, asked only about the nodes that can be on probation.

    Imported here for the reason _positions_from_db gives, so a process with no
    database still groups the nodes its files define.
    """
    if not _is_minted(node_id):
        return False
    from services import probation

    return probation.standing(node_id)


def _cluster(
    positions: dict[str, tuple[float, float]], radius_km: float
) -> tuple[dict[str, str], dict[str, tuple[float, float]]]:
    """Resolve every node to its anchor: (identities, anchor position of joined nodes).

    Pure, so the two rules in the module docstring can be read and tested as
    one function.  Pass one places every exact-equality group of two or more
    (equal at ``_SITE_DECIMALS``) as an anchor, lowest id first, and nothing
    later can move them.  Pass two walks the remaining nodes in id order: each
    joins the nearest anchor within ``radius_km`` — an earlier-placed anchor
    wins a tie — or becomes one.  Both passes run over the nodes that bring
    their own id and then over the minted ones, whose groups may join a lone
    anchor the first run left.  A radius of zero (or less) is the exact rule
    alone.
    """
    by_site: dict[tuple[float, float], list[str]] = {}
    for node_id in sorted(positions, key=lambda node_id: (_is_minted(node_id), node_id)):
        by_site.setdefault(_site_key(positions[node_id]), []).append(node_id)

    # One entry per set of coordinates, in placement order.  A minted node at
    # another node's coordinates goes where that node goes, and does not make a
    # group of it: a lone node has to be placed as it would be without company.
    sites: list[tuple[bool, bool, list[str]]] = []
    for ids in by_site.values():
        minted = _is_minted(ids[0])
        lone = sum(_is_minted(node_id) is minted for node_id in ids) == 1
        sites.append((minted, lone, ids))
    sites.sort()

    identities: dict[str, str] = {}
    joined: dict[str, tuple[float, float]] = {}
    # Anchors in placement order, each with whether it was placed as a lone
    # node; a tie in distance goes to the earlier one.
    anchors: list[tuple[str, tuple[float, float], bool]] = []

    # A candidate anchor further than this in latitude alone is out of range,
    # which keeps the pass linear-ish for a fleet of hundreds without a spatial
    # index.  The 1.01 covers the haversine/flat-earth difference at this scale.
    lat_gate = (radius_km / KM_PER_DEG_LAT) * 1.01 if radius_km > 0 else -1.0
    for _, lone, ids in sites:
        # An anchor's position is its own configured value, not the rounded key:
        # a joined node is published from it, and it must be the number the
        # anchor's own published point is computed from.
        position = positions[ids[0]]
        best: tuple[float, str, tuple[float, float]] | None = None
        if radius_km > 0:
            for anchor, anchor_position, anchor_lone in anchors:
                # Two exact-equality groups are never merged.
                if not (lone or anchor_lone) or abs(anchor_position[0] - position[0]) > lat_gate:
                    continue
                gap = _km_between(position, anchor_position)
                if gap <= radius_km and (best is None or gap < best[0]):
                    best = (gap, anchor, anchor_position)
        if best is None:
            anchors.append((ids[0], position, lone))
            identities.update(dict.fromkeys(ids, ids[0]))
        else:
            identities.update(dict.fromkeys(ids, best[1]))
            joined.update(dict.fromkeys(ids, best[2]))
    return identities, joined


def _refresh_locked() -> bool:
    """Fold every source into _positions, rebuild the identity map, re-read tx and CPI.

    Order matters only where sources disagree about the same node, and the
    live configuration wins: it is the one the pipeline is solving against and
    therefore the one whose coordinates are being published.

    Returns whether every source answered, the active config read included.  A
    source that raised keeps its previous positions while the others apply, and
    a failed active config read keeps the previous map, but the snapshot is
    behind on whatever failed, so ``_ensure_fresh`` retries after
    _ERROR_RETRY_S, not the full TTL.  When it cannot be read who is on
    probation, the site map built before stays as it is.
    """
    global _positions, _identities, _anchor_positions, _snapped_sites, _active
    complete = True
    positions = dict(_positions)
    for source in (_positions_from_db, _positions_from_files, _positions_from_live):
        try:
            positions.update(source())
        except Exception:
            # One unavailable source must not cost the others, and none of them
            # is worth failing a published payload over.  The stale answer is
            # the previous snapshot, which is a position map, not a wrong one;
            # the refresh still counts as failed, so it is retried soon.
            logger.exception("node_sites: position source %s failed", source.__name__)
            complete = False
    try:
        _active = _active_configs_from_db()
    except Exception:
        # Costs neither the positions nor the last good map.  The same database
        # read as _positions_from_db, so it is retried as soon: until it lands,
        # a node with no entry archives null tx, CPI and hardware, and the
        # solver gives it the weight it has without figures.
        logger.exception("node_sites: active config read failed, keeping the previous map")
        complete = False

    # Asked after the positions, so a node that moved and went back to probation
    # in one step is not taken in at its new place.
    on_probation = {node_id: _on_probation(node_id) for node_id in positions}
    if None in on_probation.values():
        # Not knowing is no reason to take a node out of its site or to put one
        # in: either would redraw the site until the read works again.  With no
        # site map yet there is nothing to keep, and those nodes are left out.
        if _identities:
            return False
        complete = False
    positions = {node_id: position for node_id, position in positions.items() if on_probation[node_id] is False}

    identities, joined = _cluster(positions, node_fuzz_site_km())
    # Swapped in whole rather than mutated in place, so a reader between two
    # statements never sees a node keyed on a site it has not finished joining.
    _positions = positions
    _identities = identities
    _anchor_positions = joined
    _snapped_sites = frozenset(identities[node_id] for node_id in joined)
    return complete


def _ensure_fresh() -> None:
    """Refresh an expired snapshot; the one place that sets the next expiry.

    A refresh every source answered holds for _TTL_S.  One in which a source
    failed, or which failed outright, holds for _ERROR_RETRY_S, and readers
    get the previous positions or active configs of whatever failed until a
    retry succeeds.
    """
    global _expires_at
    if time.monotonic() < _expires_at:
        return
    with _lock:
        if time.monotonic() < _expires_at:
            return
        try:
            complete = _refresh_locked()
            _expires_at = time.monotonic() + (_TTL_S if complete else _ERROR_RETRY_S)
        except Exception:
            logger.exception("node_sites: refresh failed, serving the previous snapshot")
            _expires_at = time.monotonic() + _ERROR_RETRY_S


def invalidate() -> None:
    """Expire the sites after a committed change to who is on probation.

    A node just approved is in no site until they are rebuilt, and would be
    published at a point of its own next to the ones it stands with. The lock
    waits out a rebuild already running: that one may have asked before the
    change, and sets the next expiry when it ends.
    """
    global _expires_at
    with _lock:
        _expires_at = 0.0


def site_identity(node_id: str) -> str:
    """The id this node's public offset is keyed on.

    Its own, unless it shares a site with another node — configured at the same
    coordinates, or within NODE_FUZZ_SITE_KM of that site's anchor — in which
    case the anchor's id, so every node there is displaced by one offset and
    published at one point.

    A node whose position this deployment does not know keys on itself, which
    is both the old behaviour and the safe one: the unknown case must not
    silently merge a node into somebody else's site.
    """
    if not node_id:
        return node_id
    _ensure_fresh()
    return _identities.get(node_id, node_id)


def tx_and_cpi(node_id: str) -> tuple[str | None, float | None]:
    """The illuminator callsign and CPI of this node's active config.

    (None, None) for an id the registry doesn't know, such as a synthetic node.
    """
    _ensure_fresh()
    active = _active.get(node_id)
    return (None, None) if active is None else (active.tx_callsign, active.cpi_s)


def archive_columns(node_id: str) -> dict[str, float | int | str | bool | None]:
    """ARCHIVE_COLUMNS' values from this node's active config, each as stored.

    All null for an id the registry doesn't know, such as a synthetic node.
    """
    _ensure_fresh()
    active = _active.get(node_id)
    return dict(zip(ARCHIVE_COLUMNS, _NO_ARCHIVE if active is None else active.archive, strict=True))


def site_position(node_id: str | None) -> tuple[float, float] | None:
    """The position this node is published FROM, when it is not its own.

    Only a node joined to a site by proximity answers: its published point is
    its anchor's configured position plus the site's offset, so the marker
    coincides with its site-mates' and the gap between the two receivers is
    not on the wire.  ``None`` for every other node — a lone node and a member
    of an exact-equality site are both published from their own coordinates,
    exactly as before.
    """
    if not node_id:
        return None
    _ensure_fresh()
    return _anchor_positions.get(node_id)


def site_shift_deg(node_id: str | None) -> tuple[float, float]:
    """The (dlat, dlon) from this node's own position to the one it is published from.

    The proximity join's half of the public displacement; the fuzz offset is
    the other half.  Anything derived from the node's true position — a
    coverage polygon, an arc, a trail — has to move by this as well as by the
    offset, or it would land around the node's own position while the marker
    sits at the anchor's.  (0.0, 0.0) for a node published from its own
    coordinates.
    """
    if not node_id:
        return (0.0, 0.0)
    _ensure_fresh()
    anchor = _anchor_positions.get(node_id)
    own = _positions.get(node_id)
    if anchor is None or own is None:
        return (0.0, 0.0)
    return (anchor[0] - own[0], anchor[1] - own[1])


def site_is_snapped(node_id: str | None) -> bool:
    """Whether this node's site has a member published from a position not its own.

    Such a site's true receivers are up to NODE_FUZZ_SITE_KM further from the
    published point than the fuzz alone allows for, so the uncertainty a
    client is told has to grow by that much — for every member, so the site's
    single published point carries a single honest radius.
    """
    if not node_id:
        return False
    _ensure_fresh()
    return _identities.get(node_id, node_id) in _snapped_sites


def shared_sites() -> dict[str, list[str]]:
    """{anchor node id: every node id at that site}, sites of two or more only."""
    _ensure_fresh()
    grouped: dict[str, list[str]] = {}
    for node_id, anchor in _identities.items():
        grouped.setdefault(anchor, []).append(node_id)
    return {anchor: sorted(ids) for anchor, ids in grouped.items() if len(ids) > 1}


def _near_miss_reason(
    first: str,
    second: str,
    gap_km: float,
    radius_km: float,
    positions: dict[str, tuple[float, float]],
    site_sizes: dict[tuple[float, float], int],
) -> str:
    """Why two nodes this close were left at different sites.

    Inside the radius, ``_cluster`` can split a pair two ways only: both are
    exact-equality sites (two such groups are never merged), or one of them
    joined a different, nearer anchor, so it is no anchor the other could join.
    """
    if gap_km > radius_km:
        return "beyond_radius"
    if site_sizes.get(_site_key(positions[first]), 0) > 1 and site_sizes.get(_site_key(positions[second]), 0) > 1:
        return "both_exact_sites"
    return "joined_nearer_site"


def colocation_report() -> dict:
    """Sites being shared, how each member got there, and the pairs still apart.

    ``proximity_joins`` lists every node published from an anchor's position
    rather than its own, with the true gap: that is the set of nodes this
    module has moved, and therefore what to read before changing the radius.

    ``near_misses`` is the residual audit: two nodes at different sites closer
    than twice NODE_FUZZ_SITE_KM.  Each is fuzzed independently, so if they are
    one site described twice they are publishing two samples of it.  Each
    entry carries a ``reason`` (see the module docstring) because the fix
    depends on it: widening the radius groups a ``beyond_radius`` pair and does
    nothing for the other two, which only aligning the configurations fixes.
    This is how anyone finds out there is something to fix.
    """
    _ensure_fresh()
    with _lock:
        positions = dict(_positions)
        identities = dict(_identities)
        joined = dict(_anchor_positions)
    shared = shared_sites()

    radius_km = node_fuzz_site_km()
    audit_km = 2.0 * radius_km
    joins = sorted(
        (
            {"node": node_id, "anchor": identities[node_id], "km": round(_km_between(positions[node_id], anchor), 4)}
            for node_id, anchor in joined.items()
        ),
        key=lambda entry: (entry["km"], entry["node"]),
    )

    # Members of an exact-equality group of two or more: the first rule's
    # anchors, which the second rule never merges with each other.
    site_sizes: dict[tuple[float, float], int] = {}
    for position in positions.values():
        key = _site_key(position)
        site_sizes[key] = site_sizes.get(key, 0) + 1

    node_ids = sorted(positions)
    near: list[dict] = []
    for i, first in enumerate(node_ids):
        for second in node_ids[i + 1 :]:
            if identities.get(first, first) == identities.get(second, second):
                continue
            gap_km = _km_between(positions[first], positions[second])
            if gap_km <= audit_km:
                near.append(
                    {
                        "nodes": [first, second],
                        "km": round(gap_km, 4),
                        "reason": _near_miss_reason(first, second, gap_km, radius_km, positions, site_sizes),
                    }
                )
    near.sort(key=lambda entry: entry["km"])
    return {
        "shared_sites": shared,
        "proximity_joins": joins,
        "near_misses": near,
        "merge_radius_km": radius_km,
        "audit_threshold_km": audit_km,
    }


_last_logged: tuple | None = None


def log_colocation_audit() -> dict:
    """Log the report when it changes, and return it.

    Only on change: this runs on a periodic task, and a line per cycle would be
    noise that nobody reads and therefore nobody notices a change in.
    """
    global _last_logged
    report = colocation_report()
    fingerprint = (
        tuple(sorted((k, tuple(v)) for k, v in report["shared_sites"].items())),
        tuple((entry["node"], entry["anchor"]) for entry in report["proximity_joins"]),
        tuple(tuple(entry["nodes"]) for entry in report["near_misses"]),
    )
    if fingerprint == _last_logged:
        return report
    _last_logged = fingerprint
    for node_ids in report["shared_sites"].values():
        logger.info("node_sites: %s share one receive site and one fuzz offset", ", ".join(node_ids))
    for entry in report["proximity_joins"]:
        logger.info(
            "node_sites: %s is configured %.0f m from %s and is published from that site's position, "
            "so the pair is one sample, not two (NODE_FUZZ_SITE_KM=%.3f)",
            entry["node"],
            entry["km"] * 1000.0,
            entry["anchor"],
            report["merge_radius_km"],
        )
    for entry in report["near_misses"]:
        logger.warning(
            "node_sites: %s and %s are %.0f m apart at different sites — %s — so each is fuzzed "
            "independently and the pair publishes two samples. %s",
            entry["nodes"][0],
            entry["nodes"][1],
            entry["km"] * 1000.0,
            _NEAR_MISS_WHY[entry["reason"]] % (report["merge_radius_km"] * 1000.0),
            _NEAR_MISS_FIX[entry["reason"]],
        )
    return report


# The log's account of each near-miss reason, and what an operator does about
# it.  Kept apart so a reason cannot be logged with another reason's remedy:
# widening the radius does nothing for two exact-equality sites.
_NEAR_MISS_WHY = {
    "beyond_radius": "outside the %.0f m merge radius but close enough to be one site described twice",
    "both_exact_sites": (
        "inside the %.0f m merge radius, but each is already a site of receivers configured at identical "
        "coordinates, and two such sites are never merged with each other"
    ),
    "joined_nearer_site": (
        "inside the %.0f m merge radius, but one of them already joined a different site whose anchor is "
        "nearer to it, and a node joins a site's anchor, not its members"
    ),
}
_NEAR_MISS_FIX = {
    "beyond_radius": "Align their configured rx_lat/rx_lon, or widen NODE_FUZZ_SITE_KM, to group them.",
    "both_exact_sites": "Align their configured rx_lat/rx_lon to group them; widening NODE_FUZZ_SITE_KM will not.",
    "joined_nearer_site": "Align their configured rx_lat/rx_lon to group them.",
}
