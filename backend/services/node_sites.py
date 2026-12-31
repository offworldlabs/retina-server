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

**A node keeps its placement.**  A placement is how a node is published while
it stands at one place: the key of its offset, the position it is published
from, and whether the uncertainty it declares is the wider one.  It is decided
once, when the node comes to that place, and remembered.  So a published point
stays where it is for as long as the node's own position is the same: nobody else
registering, moving, being claimed or released, going offline or leaving
probation changes it, and neither does a restart.  A node that comes back to a
place it has stood at gets the point it had there, while its owner is the same
one and no other node has its key at another position by then.  Places are
compared at 6 decimals, like everything here.

**How a node is placed at a place that is new to it**, in this order.

1. *Exact equality of the configured position.*  A second receiver registered
   with an existing node's coordinates carries the same number, at 6 decimals,
   and takes that node's placement: of its own owner's node if there is one,
   else of the one placed first.  For a node that has been placed before, and so
   has moved here, only its own verified owner's nodes count.

2. *Proximity, within NODE_FUZZ_SITE_KM, to a node of the same verified owner.*
   Sites are entered, not measured, and in practice two receivers on one roof
   are often two independently typed fixes a few tens of metres apart.  The fleet
   has produced exactly that: a fourth receiver 56 m from three at one address,
   and a receiver 16 m from a pair at another, each publishing a second sample
   of a site the first rule had already protected.  So the node joins the nearest
   one and is published *at that one's position* plus its offset — not at its own
   position plus a shared offset, which would publish the true baseline between
   the two receivers as the gap between their markers.  Only a node published
   from its own position can be joined, so every member of a site is within the
   radius of the position it is published from, and a chain of near neighbours
   cannot pull a whole street into one site.

3. *Its own position, under a key of its own* otherwise.  The first of a node's
   keys is its id, then come ``id#1``, ``id#2`` and so on.  It keeps the key it
   has at the nearest place it remembers from the same owner while no other node
   has that key and every place under it is within _SAME_KEY_KM: that is a
   position being corrected.  Any other place takes the next key.

So all nodes that have one key at a time are published from one position.

A verified owner is what services/reregistration.py means by one: an account that
confirmed the claim.  Distance says two receivers are one site only when one
person runs both, so a node without a verified owner joins nobody by the second
rule.

**Whose a place is.**  The same owner, in the third rule and for a node that
comes back, is the same account: one an administrator assigned counts like one
that confirmed the claim.  A place the node stood at with no owner belongs to the
first owner the node gets, wherever it stands by then.

**A claim** is the one other thing that can change a node's point, and only that
node's.  A second receiver usually registers before its owner claims it, so when
its verified owner changes, a node that is alone at a point of its own is placed
by the second rule again.  A release changes nothing.

**The first start.**  With nothing remembered yet, the sites are formed from
every known position at once (``_cluster``), by the same two rules without the
owners: exact groups first, then each lone node to the nearest anchor within the
radius, over node ids in sorted order.  That is how every node was published
before placements were remembered, so remembering them moves nobody, and those
sites stay as they are whoever owns their members.  No desktop was published
then, so desktops take no part in it: they are placed after it, as nodes that
are new to where they stand.

**Where it is kept.**  In ``node_sites.json`` in the runtime directory, beside
the fuzz salt, written before the new placements are served.  Only the server
writes it (``keep_on_disk``).  Without the file the next start is a first start.
A refresh in which something could not be read is served and not remembered.

**Who takes part.**  A node on probation (services/probation.py) is not
published, is not placed, and nobody is placed by it.  A node sent back to
probation finds its placements again when it leaves it.

**What a lone node keeps.**  A node placed by neither of the first two rules keys
on its own id and its own position at its first place, exactly as it did before
this module existed.

**What sharing gives up.**  Nodes at one site are published at one point, so
the map cannot distinguish them there, and a true separation up to the merge
radius is not represented.  The declared ``location_uncertainty_km`` of a node
published from another position than its own is widened by the radius so the disc
stays honest.  It is part of the placement, so it stays as still as the point
does: a node that others join later goes on declaring what it did.  At a site of
the first start every member declares the wider one if any member needs it.

**What is still only audited.**  Two nodes closer than twice the radius that
are at different sites are reported by ``colocation_report()`` and logged, so the
residual case surfaces as a warning an operator can fix.  Each report says which
of these reasons keeps the pair apart, because the remedy depends on it:

* ``different_owners`` — they are not known to have the same verified owner, so
  distance says nothing about them.
* ``beyond_radius`` — they sit outside the radius.
* ``both_exact_sites`` — each shares its coordinates with other nodes, and a
  node with company is never moved to another site.
* ``joined_nearer_site`` — one of them is published from another node's
  position, and joins are made to such a node, not to those that joined it.
* ``placed_apart`` — each was placed when the other was no candidate, and a
  point stays where it is.

Aligning the two configurations groups any of the last four.  A change of
NODE_FUZZ_SITE_KM counts for nodes placed or claimed after it.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import Counter
from typing import NamedTuple

from config.constants import node_fuzz_site_km
from core import state
from core.node_ids import DESKTOP, MINTED_SYSTEMS, system_of
from core.runtime_config import runtime_path, write_runtime_file
from services.geo import KM_PER_DEG_LAT, haversine_km

logger = logging.getLogger(__name__)

# How long a position snapshot is reused.  Node geometry changes at human speed
# — a registration, or an operator editing a config file — and the alternative
# is a database round trip and two file reads per published coordinate.
_TTL_S = 30.0

# After a failed refresh, retry sooner than the full TTL.  A refresh fails when
# it raises outright, when any one read of it raises (the database, typically),
# or when the placements could not be written; the other reads still apply.  A
# failure means the snapshot is older than it should be, not that it is wrong:
# a failed source keeps its previous positions, a failed active config read its
# previous map, and every remembered placement stands.  A runtime file that
# cannot be read, or that parses but holds no node list (a document that is not
# an object, or a "nodes" that is neither a list nor null), is skipped inside its
# source and does not count, since it will not heal in seconds.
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

# Where the placements are remembered across restarts, and the shape written there.
_PLACEMENTS_FILE = runtime_path("node_sites.json")
_FILE_VERSION = 1

# How many places are remembered per node, the current one included.
_MAX_PLACES = 16

# How far a node may be placed from every place it is remembered at under one of
# its own keys and keep that key: a corrected position, not another place.
_SAME_KEY_KM = 0.5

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


class _Owner(NamedTuple):
    """The account a node belongs to."""

    account: str
    # Whether it confirmed the claim: False for one an administrator assigned.
    verified: bool


class _Placement(NamedTuple):
    """How a node is published while it stands at one place."""

    # The node's own position, as configured.
    place: tuple[float, float]
    # The key of its offset, one of its own (_own_key) or of the node it joined.
    # Current placements with one anchor have one position: that is a site.
    anchor: str
    # The position it is published from, as the anchor's was configured.
    position: tuple[float, float]
    # Whether it declares NODE_FUZZ_SITE_KM on top of the donut.
    widened: bool
    # The account whose place this is: the first the node had since it came here,
    # wherever it stood by then.  None until it has one.
    owner: str | None

    @property
    def joined(self) -> bool:
        """Whether the node is published from a position that is not its own."""
        return _site_key(self.position) != _site_key(self.place)

    def is_own(self, node_id: str) -> bool:
        """Whether ``node_id``, whose placement this is, is published from its own
        position under a key of its own."""
        return not self.joined and (self.anchor == node_id or self.anchor.startswith(f"{node_id}#"))


class _Remembered(NamedTuple):
    """What is kept about one node."""

    # Its owner when it was placed, or when that changed since.
    owner: _Owner | None
    # Its placements at the places it has stood, the current one last.
    places: tuple[_Placement, ...]
    # How many of its own keys count as used.  The first does from its first
    # placement on, whatever that was: it may have been published before.
    keys: int


class Sites(NamedTuple):
    """The site map as one refresh built it, replaced whole and never changed, so
    a reader that asks it twice gets two answers that belong together."""

    # The current placement of every node that takes part.
    placements: dict[str, _Placement]
    # node_id -> its owner, for the nodes that have one.
    owners: dict[str, _Owner]


_lock = threading.Lock()
# node_id -> (lat, lon) as configured, last known.  Positions are overwritten,
# never dropped: a node that goes offline still stands where it stood.  Bounded
# by the number of nodes this process has ever seen.
_positions: dict[str, tuple[float, float]] = {}
# node_id -> its placements, in the order the nodes were placed.  None until the
# file has been read, or the first start made up for it.
_remembered: dict[str, _Remembered] | None = None
# Whether _remembered holds what the file does not, and whether this process
# writes the file at all.
_unsaved = False
_on_disk = False
_sites = Sites({}, {})
# node_id -> what the archive takes from its active config.  Replaced whole by
# each good read, unlike _positions: a retired node has nothing left to say here.
_active: dict[str, _ActiveConfig] = {}
_expires_at: float = 0.0


def _reset_for_tests() -> None:
    """Forget everything a restart forgets, and stop writing the file.  Tests only."""
    global _positions, _remembered, _unsaved, _on_disk, _sites, _active, _expires_at, _last_logged
    with _lock:
        _positions = {}
        _remembered = None
        _unsaved = _on_disk = False
        _sites = Sites({}, {})
        _active = {}
        _expires_at = 0.0
        _last_logged = None


def keep_on_disk() -> None:
    """Let this process write the placements file.  The server says so as it starts.

    Any other process that comes to import this module (a script, the contract
    generator) reads the file and keeps what it adds to itself, so it cannot put
    its own view of the fleet over the server's.
    """
    global _on_disk, _expires_at
    with _lock:
        _on_disk = True
        # Expired, so what this process placed before now is written before it is served.
        _expires_at = 0.0


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _site_of(lat, lon) -> tuple[float, float] | None:
    """A usable configured position, or None."""
    if not _is_num(lat) or not _is_num(lon) or abs(lat) > 90 or abs(lon) > 180:
        return None
    return (float(lat), float(lon))


def _site_key(position: tuple[float, float]) -> tuple[float, float]:
    """The equality key for a position: the same site carries the same number."""
    return (round(position[0], _SITE_DECIMALS), round(position[1], _SITE_DECIMALS))


def _own_key(node_id: str, number: int) -> str:
    """A node's own keys, in the order they are used: its id, ``id#1``, ``id#2``."""
    return node_id if number == 0 else f"{node_id}#{number}"


def _live_site(info: dict | None) -> tuple[float, float] | None:
    """The position in a connected node's entry."""
    cfg = (info or {}).get("config") or {}
    return _site_of(cfg.get("rx_lat"), cfg.get("rx_lon"))


def _positions_from_live() -> dict[str, tuple[float, float]]:
    with state.connected_nodes_lock:
        snapshot = list(state.connected_nodes.items())
    out = {}
    for node_id, info in snapshot:
        site = _live_site(info)
        if node_id and site is not None:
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


def _owners_from_db() -> dict[str, _Owner]:
    """The owner of every node that has one, verified or assigned.  Driven as
    _positions_from_db is, for the same reasons."""
    from sqlalchemy import select

    from core.nodes import NodeClaim
    from services.publication import _sync_engine

    with _sync_engine().connect() as conn:
        rows = conn.execute(
            select(NodeClaim.node_id, NodeClaim.user_id, NodeClaim.verified).where(NodeClaim.user_id.is_not(None))
        )
        return {node_id: _Owner(account, verified) for node_id, account, verified in rows if account}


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


def _pair(value) -> tuple[float, float]:
    """A position as the file holds it, or ValueError."""
    lat, lon = value
    site = _site_of(lat, lon)
    if site is None:
        raise ValueError("not a position")
    return site


def _parsed(doc) -> dict[str, _Remembered]:
    """The placements a document of ``_save`` holds, or an exception for any other."""
    if doc["version"] != _FILE_VERSION:
        raise ValueError("not a version this code writes")
    out = {}
    for entry in doc["nodes"]:
        places = tuple(
            _Placement(_pair(p["place"]), p["anchor"], _pair(p["position"]), p["widened"], p["owner"])
            for p in entry["places"]
        )
        ids = [entry["node_id"], *(p.anchor for p in places)]
        if not places or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("a node without an id or a place")
        owner = None if entry["owner"] is None else _Owner(*entry["owner"])
        accounts = [p.owner for p in places if p.owner is not None] + ([owner.account] if owner else [])
        if not all(isinstance(account, str) for account in accounts):
            raise ValueError("an owner of another type")
        flags = [p.widened for p in places] + ([owner.verified] if owner else [])
        if any(type(flag) is not bool for flag in flags) or type(entry["keys"]) is not int or entry["keys"] < 1:
            raise ValueError("a flag or a number of keys of another type")
        out[entry["node_id"]] = _Remembered(owner, places, entry["keys"])
    return out


def _load() -> dict[str, _Remembered] | None:
    """What the file remembers, or None when there is none to use.

    Raises OSError when there is a file and it cannot be read, which is no reason
    to start over.  One that holds something else will not heal, and starting
    over gives back the sites the first start made.
    """
    try:
        raw = _PLACEMENTS_FILE.read_bytes()
    except FileNotFoundError:
        return None
    try:
        return _parsed(json.loads(raw))
    except (KeyError, TypeError, ValueError):
        logger.exception("node_sites: %s is not a placements file, forming the sites again", _PLACEMENTS_FILE)
        return None


def _save(remembered: dict[str, _Remembered]) -> None:
    """Write the placements, in placement order.  The numbers are written so that
    they read back exactly: a joined node is published from the position kept here."""
    nodes = [
        {"node_id": node_id, **known._asdict(), "places": [p._asdict() for p in known.places]}
        for node_id, known in remembered.items()
    ]
    write_runtime_file(_PLACEMENTS_FILE, json.dumps({"version": _FILE_VERSION, "nodes": nodes}))


def _cluster(
    positions: dict[str, tuple[float, float]], radius_km: float
) -> tuple[dict[str, str], dict[str, tuple[float, float]]]:
    """Resolve every node to its anchor: (identities, anchor position of joined nodes).

    Pure, so the two rules in the module docstring can be read and tested as
    one function.  Pass one places every exact-equality group of two or more
    (equal at ``_SITE_DECIMALS``) as an anchor, lowest id first, and nothing
    later can move them.  Pass two walks the remaining nodes in id order: each
    joins the nearest anchor within ``radius_km`` — an earlier-placed anchor
    wins a tie — or becomes one.  A radius of zero (or less) is the exact rule
    alone.
    """
    by_site: dict[tuple[float, float], list[str]] = {}
    for node_id, position in positions.items():
        by_site.setdefault(_site_key(position), []).append(node_id)

    identities: dict[str, str] = {}
    joined: dict[str, tuple[float, float]] = {}
    # Anchors in placement order; a tie in distance goes to the earlier one.
    anchors: list[tuple[str, tuple[float, float]]] = []

    # An anchor's position is its own configured value, not the rounded key:
    # a joined node is published from it, and it must be the number the
    # anchor's own published point is computed from.
    groups = sorted(((min(ids), ids) for ids in by_site.values() if len(ids) > 1), key=lambda g: g[0])
    for anchor, ids in groups:
        anchors.append((anchor, positions[anchor]))
        for node_id in ids:
            identities[node_id] = anchor

    # A candidate anchor further than this in latitude alone is out of range,
    # which keeps the pass linear-ish for a fleet of hundreds without a spatial
    # index.  The 1.01 covers the haversine/flat-earth difference at this scale.
    lat_gate = (radius_km / KM_PER_DEG_LAT) * 1.01 if radius_km > 0 else -1.0
    singles = sorted(ids[0] for ids in by_site.values() if len(ids) == 1)
    for node_id in singles:
        position = positions[node_id]
        best: tuple[float, str, tuple[float, float]] | None = None
        if radius_km > 0:
            for anchor, anchor_position in anchors:
                if abs(anchor_position[0] - position[0]) > lat_gate:
                    continue
                gap = _km_between(position, anchor_position)
                if gap <= radius_km and (best is None or gap < best[0]):
                    best = (gap, anchor, anchor_position)
        if best is None:
            anchors.append((node_id, position))
            identities[node_id] = node_id
        else:
            identities[node_id] = best[1]
            joined[node_id] = best[2]
    return identities, joined


def _first_placements(
    positions: dict[str, tuple[float, float]], absent: set[str], owners: dict[str, _Owner], radius_km: float
) -> dict[str, _Remembered]:
    """Every node placed at once by ``_cluster``, with nothing remembered yet.

    The sites are formed from every known position, so each comes out at the
    point it has.  A node in ``absent`` is remembered only when others are keyed
    on it, which uses its first key.
    """
    identities, joined = _cluster(positions, radius_km)
    snapped = {identities[node_id] for node_id in joined if node_id not in absent}
    keyed_on = {anchor for node_id, anchor in identities.items() if node_id not in absent}
    out = {}
    for node_id, anchor in identities.items():
        if node_id not in absent or node_id in keyed_on:
            owner = owners.get(node_id)
            account = owner.account if owner else None
            placement = _Placement(positions[node_id], anchor, positions[anchor], anchor in snapped, account)
            out[node_id] = _Remembered(owner, (placement,), 1)
    return out


def _beside(place: tuple[float, float], other: _Placement, owner: str | None) -> _Placement:
    """The placement at ``place`` of a node published where ``other`` is."""
    joined = _site_key(other.position) != _site_key(place)
    return _Placement(place, other.anchor, other.position, other.widened or joined, owner)


class _Standing:
    """Who stands where while nodes are being placed, in placement order."""

    def __init__(self, owners: dict[str, _Owner], radius_km: float):
        self.placements: dict[str, _Placement] = {}
        # Those on probation.  Nobody is placed by them, but their keys are in
        # use: each finds its placement again.
        self.aside: dict[str, _Placement] = {}
        self._owners = owners
        self._radius_km = radius_km

    def _of_same_owner(self, node_id: str) -> list[_Placement]:
        """The other placements of the node's verified owner, none without one."""
        owner = self._owners.get(node_id)
        if owner is None or not owner.verified:
            return []
        return [p for other, p in self.placements.items() if other != node_id and self._owners.get(other) == owner]

    def exact(self, node_id: str, place: tuple[float, float], *, anybody: bool) -> _Placement | None:
        """Rule 1: a node at the same coordinates, its own owner's first."""
        key = _site_key(place)
        candidates = self._of_same_owner(node_id) + (list(self.placements.values()) if anybody else [])
        # The latitude first: rounding every node of the fleet costs more.
        same = (p for p in candidates if abs(p.place[0] - place[0]) < 1e-5 and _site_key(p.place) == key)
        return next(same, None)

    def near(self, node_id: str, place: tuple[float, float]) -> _Placement | None:
        """Rule 2: the nearest node of the same verified owner that is published
        from its own position, the one placed first on a tie."""
        if self._radius_km <= 0:
            return None
        gaps = [(_km_between(place, p.place), p) for p in self._of_same_owner(node_id) if not p.joined]
        return min((g for g in gaps if g[0] <= self._radius_km), key=lambda g: g[0], default=(0.0, None))[1]

    def elsewhere(self, node_id: str, key: str, position: tuple[float, float]) -> bool:
        """Whether another node has ``key`` at another position than this one."""
        others = (p for nodes in (self.placements, self.aside) for other, p in nodes.items() if other != node_id)
        return any(p.anchor == key and _site_key(p.position) != _site_key(position) for p in others)


def _by_itself(
    node_id: str,
    place: tuple[float, float],
    owner: str | None,
    known: _Remembered | None,
    standing: _Standing,
) -> tuple[_Placement, int]:
    """Rule 3: the placement, and how many of the node's keys are used with it."""
    if known is None:
        return _Placement(place, _own_key(node_id, 0), place, False, owner), 1
    # Another owner's places have no part in it, not even as the nearest one.
    others = {p.anchor for p in known.places if p.owner != owner}
    gaps = [(_km_between(place, p.place), p) for p in known.places if p.anchor not in others]
    own = [(gap, p.anchor) for gap, p in gaps if p.is_own(node_id)]
    if own:
        _, key = min(own)
        near = all(gap <= _SAME_KEY_KM for gap, p in gaps if p.anchor == key)
        if near and not standing.elsewhere(node_id, key, place):
            return _Placement(place, key, place, False, owner), known.keys
    return _Placement(place, _own_key(node_id, known.keys), place, False, owner), known.keys + 1


def _placed(
    remembered: dict[str, _Remembered],
    positions: dict[str, tuple[float, float]],
    absent: set[str],
    owners: dict[str, _Owner],
    radius_km: float,
    *,
    claims: bool,
) -> dict[str, _Remembered]:
    """``remembered`` with every node of ``positions`` placed where it stands now.

    Pure, like ``_cluster``.  The nodes in ``absent`` take no part and keep what
    is remembered of them.  A node that is remembered and has no known position
    stands where it was placed last.  ``claims`` is whether to act on a change of
    owner, which happens once per change, so only a result that is kept may.
    """
    accounts = {node_id: owner.account for node_id, owner in owners.items()}
    # A place that had no owner so far is the present one's from here on.
    remembered = {
        node_id: known._replace(places=tuple(p._replace(owner=p.owner or accounts.get(node_id)) for p in known.places))
        for node_id, known in remembered.items()
    }
    out = dict(remembered)
    standing = _Standing(owners, radius_km)
    for node_id, known in remembered.items():
        current = known.places[-1]
        still = _site_key(positions.get(node_id, current.place)) == _site_key(current.place)
        if node_id in absent:
            standing.aside[node_id] = current
        elif still:
            standing.placements[node_id] = current

    def put(node_id: str, placement: _Placement, owner: _Owner | None, keys: int) -> None:
        known, key = out.pop(node_id, None), _site_key(placement.place)
        # A place that got another key keeps both: the earlier one was used there.
        others = [p for p in known.places if (_site_key(p.place), p.anchor) != (key, placement.anchor)] if known else []
        out[node_id] = _Remembered(owner, (*others, placement)[-_MAX_PLACES:], keys)
        standing.placements.pop(node_id, None)
        standing.placements[node_id] = placement

    # Those that come back to a place before those that are new to one, so the
    # latter find everybody who is there.  A place is as good as new when it was
    # another owner's, or its key has gone on to another position meanwhile.
    arrivals = []
    for node_id in sorted(positions.keys() - standing.placements.keys() - absent):
        known, key, account = remembered.get(node_id), _site_key(positions[node_id]), accounts.get(node_id)
        here = [p for p in known.places if _site_key(p.place) == key and p.owner == account] if known else []
        earlier = here[-1] if here else None
        if known and earlier and not standing.elsewhere(node_id, earlier.anchor, earlier.position):
            put(node_id, earlier, known.owner, known.keys)
        else:
            arrivals.append(node_id)
    for node_id in arrivals:
        place, owner, account = positions[node_id], owners.get(node_id), accounts.get(node_id)
        known = remembered.get(node_id)
        found = standing.exact(node_id, place, anybody=known is None) or standing.near(node_id, place)
        if found:
            put(node_id, _beside(place, found, account), owner, known.keys if known else 1)
        else:
            placement, keys = _by_itself(node_id, place, account, known, standing)
            put(node_id, placement, owner, keys)

    # Those claimed since they were placed, the last placed first: of two claimed
    # together, the newer one joins the older.
    for node_id in reversed(list(out)) if claims else ():
        known, owner = out[node_id], owners.get(node_id)
        if node_id in absent or owner == known.owner:
            continue
        out[node_id] = known._replace(owner=owner)
        current = known.places[-1]
        alone = [p.anchor for p in standing.placements.values()].count(current.anchor) == 1
        if alone and current.is_own(node_id):
            found = standing.near(node_id, current.place)
            if found:
                put(node_id, _beside(current.place, found, current.owner), owner, known.keys)
    return out


def _refresh_locked() -> bool:
    """Fold every source into _positions, place whoever is new or has moved, re-read tx and CPI.

    Order matters only where sources disagree about the same node, and the
    live configuration wins: it is the one the pipeline is solving against and
    therefore the one whose coordinates are being published.

    Returns whether everything was read, the active configs included, and the
    placements are on disk where they belong there.  A read that raised costs
    only its own answer, but the snapshot is behind on it, so ``_ensure_fresh``
    retries after _ERROR_RETRY_S, not the full TTL.  Placements are remembered
    only from a refresh that read everything they rest on.
    """
    global _positions, _remembered, _unsaved, _sites, _active
    settled = True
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
            settled = False
    _positions = positions

    if _remembered is None:
        try:
            _remembered = _load()
        except OSError:
            logger.exception("node_sites: could not read %s, remembering nothing until it can be", _PLACEMENTS_FILE)
            settled = False
    known = _remembered or {}

    try:
        owners = _owners_from_db()
    except Exception:
        logger.exception("node_sites: owner read failed, keeping the owners the placements were made with")
        owners = {node_id: node.owner for node_id, node in known.items() if node.owner is not None}
        settled = False

    # Asked after the positions, so a node that moved and went back to probation
    # in one step is not taken in at its new place.  Not knowing is no reason to
    # take a node out of the map, or to put one in that was not there.
    on_probation = {node_id: _on_probation(node_id) for node_id in positions.keys() | known.keys()}
    settled = settled and None not in on_probation.values()
    there = _sites.placements or known
    absent = {n for n, answer in on_probation.items() if answer or (answer is None and n not in there)}

    before = _remembered
    if before is None:
        others = {node_id: position for node_id, position in positions.items() if system_of(node_id) != DESKTOP}
        before = _first_placements(others, absent, owners, node_fuzz_site_km())
    placed = _placed(before, positions, absent, owners, node_fuzz_site_km(), claims=settled)
    complete = settled
    if settled:
        _unsaved = _unsaved or placed != _remembered
        _remembered = placed
        if _unsaved and _on_disk:
            try:
                _save(placed)
                _unsaved = False
            except Exception:
                # Served all the same: what is in memory holds until a retry lands.
                logger.exception("node_sites: could not write %s", _PLACEMENTS_FILE)
                complete = False
    # Swapped in whole rather than mutated in place, so no reader finds a node
    # keyed on a site it has not finished joining.
    _sites = Sites({node_id: node.places[-1] for node_id, node in placed.items() if node_id not in absent}, owners)

    try:
        _active = _active_configs_from_db()
    except Exception:
        # Costs neither the positions nor the last good map.  The same database
        # read as _positions_from_db, so it is retried as soon: until it lands,
        # a node with no entry archives null tx, CPI and hardware, and the
        # solver gives it the weight it has without figures.
        logger.exception("node_sites: active config read failed, keeping the previous map")
        complete = False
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
    """Expire the sites after a committed change to where a node stands or to who
    is on probation.

    Until they are rebuilt, a node that moved has the placement of the place it
    left, and one just approved has none. The lock waits out a rebuild already
    running: that one may have asked before the change, and sets the next expiry
    when it ends.
    """
    global _expires_at
    with _lock:
        _expires_at = 0.0


def snapshot(node_id: str | None = None, at: tuple[float, float] | None = None) -> Sites:
    """The site map as it is now, for a reader that needs more than one answer from it.

    A node's key and its position are one placement: taken from two different
    maps they would make a point that is neither the old nor the new one.

    ``at`` is where the caller has ``node_id``.  If the node has moved there and
    nothing expired the map since, it is rebuilt first.
    """
    _ensure_fresh()
    placement = _sites.placements.get(node_id) if node_id else None
    if placement and at and _site_key(at) != _site_key(placement.place):
        live = _live_site(state.connected_nodes.get(node_id))
        if live and _site_key(live) == _site_key(at):
            invalidate()
            _ensure_fresh()
    return _sites


def site_identity(node_id: str, sites: Sites | None = None) -> str:
    """The key of this node's public offset: its placement's anchor.

    A node whose position this deployment does not know keys on itself, and so
    does one on probation: the unknown case must not silently merge a node into
    somebody else's site.
    """
    if not node_id:
        return node_id
    placement = (sites or snapshot()).placements.get(node_id)
    return node_id if placement is None else placement.anchor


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


def site_position(
    node_id: str | None, sites: Sites | None = None, at: tuple[float, float] | None = None
) -> tuple[float, float] | None:
    """The position this node is published FROM, when it is not its own.

    Only a node placed at a site some distance away answers: its published point
    is that site's position plus the site's offset, so the marker coincides with
    its site-mates' and the gap between the two receivers is not on the wire.
    ``None`` for every other node — a lone node and a member of an
    exact-equality site are both published from their own coordinates.

    ``at`` is where the caller has the node, for one that may be behind a move:
    an offset goes with its own placement's position only.
    """
    if not node_id:
        return None
    placement = (sites or snapshot()).placements.get(node_id)
    if placement is None or _site_key(placement.position) == _site_key(at or placement.place):
        return None
    return placement.position


def site_shift_deg(
    node_id: str | None, sites: Sites | None = None, at: tuple[float, float] | None = None
) -> tuple[float, float]:
    """The (dlat, dlon) from this node's own position to the one it is published from.

    The proximity join's half of the public displacement; the fuzz offset is
    the other half.  Anything derived from the node's true position — a
    coverage polygon, an arc, a trail — has to move by this as well as by the
    offset, or it would land around the node's own position while the marker
    sits at the anchor's.  (0.0, 0.0) for a node published from its own
    coordinates.  ``at`` is as in ``site_position``.
    """
    if not node_id:
        return (0.0, 0.0)
    placement = (sites or snapshot()).placements.get(node_id)
    if placement is None:
        return (0.0, 0.0)
    at = at or placement.place
    if _site_key(placement.position) == _site_key(at):
        return (0.0, 0.0)
    return (placement.position[0] - at[0], placement.position[1] - at[1])


def site_is_snapped(node_id: str | None) -> bool:
    """Whether this node declares the wider uncertainty.

    A node published from another position than its own is up to
    NODE_FUZZ_SITE_KM further from the published point than the fuzz alone allows
    for.  Part of the placement, so it changes only when the node's point may.
    """
    if not node_id:
        return False
    placement = snapshot().placements.get(node_id)
    return placement is not None and placement.widened


def shared_sites(sites: Sites | None = None) -> dict[str, list[str]]:
    """{anchor: every node id at that site}, sites of two or more only."""
    grouped: dict[str, list[str]] = {}
    for node_id, placement in sorted((sites or snapshot()).placements.items()):
        grouped.setdefault(placement.anchor, []).append(node_id)
    return {anchor: ids for anchor, ids in grouped.items() if len(ids) > 1}


def _near_miss_reason(first: str, second: str, gap_km: float, radius_km: float, sites: Sites, company: Counter) -> str:
    """Why two nodes this close are at different sites, as the module docstring lists the reasons."""
    owner = sites.owners.get(first)
    if owner is None or not owner.verified or owner != sites.owners.get(second):
        return "different_owners"
    if gap_km > radius_km:
        return "beyond_radius"
    pair = (sites.placements[first], sites.placements[second])
    if all(company[_site_key(p.place)] > 1 for p in pair):
        return "both_exact_sites"
    return "joined_nearer_site" if any(p.joined for p in pair) else "placed_apart"


def colocation_report() -> dict:
    """Sites being shared, how each member got there, and the pairs still apart.

    ``proximity_joins`` lists every node published from another position than its
    own, with the true gap between the two.

    ``near_misses`` is the residual audit: two nodes at different sites closer
    than twice NODE_FUZZ_SITE_KM.  Each is fuzzed independently, so if they are
    one site described twice they are publishing two samples of it.  Each
    entry carries a ``reason`` (see the module docstring) because the remedy
    depends on it.  This is how anyone finds out there is something to fix.
    Nodes on probation are left out: they are not published.
    """
    sites = snapshot()
    placements = sites.placements

    radius_km = node_fuzz_site_km()
    audit_km = 2.0 * radius_km
    joins = sorted(
        (
            {"node": node_id, "anchor": p.anchor, "km": round(_km_between(p.place, p.position), 4)}
            for node_id, p in placements.items()
            if p.joined
        ),
        key=lambda entry: (entry["km"], entry["node"]),
    )

    # How many nodes stand at each set of coordinates.
    company = Counter(_site_key(p.place) for p in placements.values())

    node_ids = sorted(placements)
    near: list[dict] = []
    for i, first in enumerate(node_ids):
        for second in node_ids[i + 1 :]:
            if placements[first].anchor == placements[second].anchor:
                continue
            gap_km = _km_between(placements[first].place, placements[second].place)
            if gap_km <= audit_km:
                near.append(
                    {
                        "nodes": [first, second],
                        "km": round(gap_km, 4),
                        "reason": _near_miss_reason(first, second, gap_km, radius_km, sites, company),
                    }
                )
    near.sort(key=lambda entry: entry["km"])
    return {
        "shared_sites": shared_sites(sites),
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
        tuple((*entry["nodes"], entry["reason"]) for entry in report["near_misses"]),
    )
    if fingerprint == _last_logged:
        return report
    _last_logged = fingerprint
    for node_ids in report["shared_sites"].values():
        logger.info("node_sites: %s share one receive site and one fuzz offset", ", ".join(node_ids))
    for entry in report["proximity_joins"]:
        logger.info(
            "node_sites: %s is configured %.0f m from site %s and is published from that site's position, "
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
# aligning the configurations is no advice for two people's receivers.
_NEAR_MISS_WHY = {
    "different_owners": (
        "closer than twice the %.0f m merge radius, but not known to have the same verified owner, and "
        "distance only groups the receivers of one owner"
    ),
    "beyond_radius": "outside the %.0f m merge radius but close enough to be one site described twice",
    "both_exact_sites": (
        "inside the %.0f m merge radius, but each is already a site of receivers configured at identical "
        "coordinates, and two such sites are never merged with each other"
    ),
    "joined_nearer_site": (
        "inside the %.0f m merge radius, but one of them is already published from another site's position, "
        "and a node joins the nodes a site was formed at, not those that joined it"
    ),
    "placed_apart": (
        "inside the %.0f m merge radius, but each was placed when the other was no candidate, and a "
        "published point stays where it is"
    ),
}
_NEAR_MISS_FIX = {
    "different_owners": "If one person runs both, they are grouped once that person has claimed both.",
    "beyond_radius": (
        "Align their configured rx_lat/rx_lon to group them; a wider NODE_FUZZ_SITE_KM counts only for "
        "nodes placed or claimed after it."
    ),
    "both_exact_sites": "Align their configured rx_lat/rx_lon to group them; widening NODE_FUZZ_SITE_KM will not.",
    "joined_nearer_site": "Align their configured rx_lat/rx_lon to group them.",
    "placed_apart": "Align their configured rx_lat/rx_lon to group them.",
}
