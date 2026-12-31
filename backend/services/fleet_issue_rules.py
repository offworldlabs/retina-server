"""What the server can tell is wrong with a node from a day's record.

``assess`` reads one day's entries (services.fleet_history.day_records) and says,
for each kind of issue the server can judge, which nodes have it and which do
not. It writes nothing: services.fleet_data.apply_findings opens, keeps and
closes the issues from what it returns.

Only what the server holds itself is judged here: how long a node has been
silent, the versions it reports, how much of its radio's data it processed, and
whether its day produced detections and tracks. Issues that need Mender or
Cloudflare (failed deployments, a tunnel down) are not this module's, and it
never closes one.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from statistics import median
from typing import Any

SEVERITIES = ("High", "Medium", "Low", "Info")

OFFLINE = "Offline"
OVERDUE = "Check-in overdue"
OS_DIFFERS = "OS version differs from fleet"
APP_DIFFERS = "retina-node version differs"
DEV_BUILD = "Dev build"
NO_DATA = "Tracker: no data"
NO_TRACKS = "Tracker: no tracks"
RADIO_LOSS = "Radio: losing data"

# These are every kind judged here. An issue of any other kind is left as it is.

# The kinds the server can judge on what it holds today, on a node it hears
# from. The fleet check's findings of these are left to the daily check here.
# The versions are not among them until nodes report theirs.
JUDGED_HERE = frozenset({OFFLINE, OVERDUE, NO_DATA, NO_TRACKS, RADIO_LOSS})

# A kind the fleet check writes, from Mender's side, for a node the server is
# not hearing from. From here it is the same trouble as these.
STANDS_FOR = {"Radar server not receiving data": (OFFLINE, OVERDUE)}

HOUR_S = 3600
OVERDUE_S = 26 * HOUR_S
OFFLINE_S = 48 * HOUR_S

# A new node has this long to be brought fully online before a finding counts.
GRACE_DAYS = 14
# How much of the day a node's data has to have arrived for its tracks to be judged.
TRACKER_MIN_UP_PCT = 50.0
# A node loses its radio's data when it processes less than this much of it, or
# less than half of what it usually does. A node too slow for its frames sits
# near 50% for good, so what is usual is the node's own.
RADIO_MIN_PCT = 25.0
USUAL_DAYS = 7
USUAL_MIN_DAYS = 3
# How many nodes have to report a version before one is the fleet's standard.
STANDARD_MIN_NODES = 3

LAB = "Lab"
RETIRED = "Retired"


@dataclass(frozen=True)
class Finding:
    severity: str
    detail: str
    known: bool = False
    # What it would rate were the node not a lab, where the lab's cap is what
    # holds it lower: kept with the issue, to give back if the type changes.
    uncapped: str | None = None


def _worse(a: str, b: str) -> bool:
    return SEVERITIES.index(a) < SEVERITIES.index(b)


def _capped(severity: str, cap: str) -> str:
    return cap if _worse(severity, cap) else severity


def standard(records: Mapping[str, Mapping[str, Any]], types: Mapping[str, str | None], key: str) -> str | None:
    """The version most of the fleet reports under `key`, labs, retired nodes
    and dev builds aside. None when too few report one or no one version leads."""
    versions = Counter(
        str(record[key])
        for node_id, record in records.items()
        if record.get(key) and "-dev" not in str(record[key]) and types.get(node_id) not in (LAB, RETIRED)
    )
    if sum(versions.values()) < STANDARD_MIN_NODES:
        return None
    (first, most), *rest = versions.most_common(2)
    return None if rest and rest[0][1] == most else first


def usual_radio_shares(days: Iterable[Mapping[str, Any]], date: str) -> dict[str, float]:
    """How much of its radio's data each node processed on a usual day before
    `date`, in percent: the median of its last USUAL_DAYS recorded days with the
    figure, for a node with USUAL_MIN_DAYS of them. A day the node was found
    losing data is not one, or a long fault would become what is usual."""
    shares: dict[str, list[float]] = {}
    for day in sorted(days, key=lambda d: str(d["date"]), reverse=True):
        if str(day["date"]) >= date:
            continue
        for node_id, record in day["nodes"].items():
            share, kept = record.get("radioShare24h"), shares.setdefault(node_id, [])
            if isinstance(share, (int, float)) and not record.get("radio_loss") and len(kept) < USUAL_DAYS:
                kept.append(share)
    return {node_id: median(kept) for node_id, kept in shares.items() if len(kept) >= USUAL_MIN_DAYS}


def _node_rules(rules: Iterable[Mapping[str, Any]], node_id: str, kind: str) -> list[Mapping[str, Any]]:
    """The rules written for this node that take in this kind of issue."""
    matched = []
    for rule in rules:
        nodes, kinds = rule.get("nodes"), rule.get("issues")
        if isinstance(nodes, list) and node_id in nodes and (not isinstance(kinds, list) or kind in kinds):
            matched.append(rule)
    return matched


def _rated(
    severity: str,
    detail: str,
    node_id: str,
    kind: str,
    record: Mapping[str, Any],
    node_type: str | None,
    rules: Iterable[Mapping[str, Any]],
) -> Finding:
    """The finding as it is kept, once the rules on severity have been applied:
    a new node's grace, a lab's cap, then whatever is written for the node."""
    days = record.get("daysSinceFirstOnline")
    if severity != "Info" and isinstance(days, int) and days < GRACE_DAYS:
        severity, detail = "Info", f"{detail} New node (grace period)."
    known = False
    matched = _node_rules(rules, node_id, kind)

    def ruled(rating: str) -> str:
        for rule in matched:
            if rule.get("severity") in SEVERITIES:
                rating = rule["severity"]
            if rule.get("max_severity") in SEVERITIES:
                rating = _capped(rating, rule["max_severity"])
        return rating

    for rule in matched:
        known = known or rule.get("known") is True
    if node_type != LAB:
        return Finding(ruled(severity), detail, known)
    rated, otherwise = ruled(_capped(severity, "Low")), ruled(severity)
    return Finding(rated, detail, known, otherwise if otherwise != rated else None)


def assess(
    records: Mapping[str, Mapping[str, Any]],
    last_seen: Mapping[str, float | None],
    types: Mapping[str, str | None],
    rules: Iterable[Mapping[str, Any]],
    now: float,
    usual_radio: Mapping[str, float] | None = None,
) -> tuple[dict[tuple[str, str], Finding], set[tuple[str, str]]]:
    """What is wrong at `now` (epoch seconds) and what is confirmed not to be.

    `records` is a day's entries by node, `last_seen` when the server last
    heard from each, `types` each node's type from the fleet data, and `rules`
    the issues file's rules: one with ``nodes`` may carry ``severity`` or
    ``max_severity``, ``known``, and ``issues`` to keep it to some kinds.
    `usual_radio` is what ``usual_radio_shares`` gives for the day.

    Returns the findings by (node, kind) and the (node, kind) pairs judged
    clear. A pair in neither could not be judged, and its issue, if it has
    one open, is left open.
    """
    rules = list(rules)
    found: dict[tuple[str, str], Finding] = {}
    clear: set[tuple[str, str]] = set()
    standards = {
        OS_DIFFERS: standard(records, types, "os_version"),
        APP_DIFFERS: standard(records, types, "retina_node"),
    }

    for node_id, record in records.items():
        node_type = types.get(node_id)
        if node_type == RETIRED:
            continue

        def find(kind: str, severity: str, detail: str, node_id=node_id, record=record, node_type=node_type) -> None:
            found[(node_id, kind)] = _rated(severity, detail, node_id, kind, record, node_type, rules)

        heard = last_seen.get(node_id)
        silent = None if heard is None else now - heard
        offline = silent is not None and silent > OVERDUE_S
        if silent is not None:
            since = datetime.fromtimestamp(heard or 0, UTC).strftime("%Y-%m-%d %H:%M")
            kind = OFFLINE if silent > OFFLINE_S else OVERDUE if offline else None
            if kind:
                find(kind, "Medium", f"The server has not heard from it since {since} UTC.")
            clear.update((node_id, other) for other in (OFFLINE, OVERDUE) if other != kind)

        os_version = str(record.get("os_version") or "")
        if os_version:
            if "-dev" in os_version:
                find(DEV_BUILD, "Info", f"On {os_version}.")
            else:
                clear.add((node_id, DEV_BUILD))
        for kind, version in ((OS_DIFFERS, os_version), (APP_DIFFERS, str(record.get("retina_node") or ""))):
            usual = standards[kind]
            if not version or not usual:
                continue
            if version != usual and "-dev" not in version:
                # Out of date matters less while the node cannot take an update.
                detail = f"On {version}; fleet standard is {usual}."
                find(
                    kind,
                    "Info" if offline else "Medium",
                    f"{detail} Offline, so it cannot update." if offline else detail,
                )
            else:
                clear.add((node_id, kind))

        # A node that checked in is judged on what it sent. No detections at
        # all is judged however little of the day its data arrived; tracks
        # only where it was up for enough of the day to have formed some.
        if offline or record.get("state") != "ok":
            continue
        processed, usually = record.get("radioShare24h"), (usual_radio or {}).get(node_id)
        if isinstance(processed, (int, float)):
            if processed < RADIO_MIN_PCT or (usually is not None and processed < usually / 2):
                compared = "" if usually is None else f"; {usually:.0f}% on a usual day"
                find(RADIO_LOSS, "Medium", f"Processed {processed:.0f}% of its radio's data{compared}.")
            else:
                clear.add((node_id, RADIO_LOSS))
        up = record.get("availability24h")
        detections, tracks = record.get("detections_day"), record.get("tracks_day")
        if detections is None:
            continue
        if detections == 0:
            find(NO_DATA, "Medium", "Checked in during the day and sent no detections.")
            clear.add((node_id, NO_TRACKS))
            continue
        clear.add((node_id, NO_DATA))
        if not isinstance(up, (int, float)) or up < TRACKER_MIN_UP_PCT:
            continue
        if tracks == 0:
            find(NO_TRACKS, "Medium", f"{detections:,.0f} detections in the day and no tracks.")
        elif tracks is not None:
            clear.add((node_id, NO_TRACKS))

    return found, {pair for pair in clear if pair not in found}
