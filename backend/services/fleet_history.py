"""The fleet's daily record: one entry per node per UTC day, for Fleet Analytics.

``day_records`` turns what the server holds about each node at the end of a day
into that day's entry, and ``record`` reads those things and writes the entries
into the history file (services.fleet_data). Nothing here changes a node, the
registry or the database: it reads what the admin console's own routes read and
appends to one runtime file.

The day in progress is written again every hour from the server's rolling
24-hour figures, and once more just after midnight UTC, when those figures
describe the day that just ended: that last write is the day's record.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import orjson
from sqlalchemy.ext.asyncio import AsyncSession

from core import state
from services import fleet_data, fleet_issue_rules
from services.fleet import build_fleet
from services.node_report_store import all_reports

logger = logging.getLogger(__name__)

DAY_S = 86400

# A node the registry no longer counts is not recorded.
_NOT_RECORDED = frozenset({"retired"})


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _seconds(moment: Any) -> float | None:
    """A time the server gives as epoch seconds or as ISO text, in epoch seconds."""
    if isinstance(moment, str):
        try:
            return datetime.fromisoformat(moment).timestamp()
        except ValueError:
            return None
    return _number(moment)


def open_counts(issues: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """How many issues each node has open at each severity."""
    by_node: dict[str, dict[str, int]] = {}
    for issue in issues:
        if issue.get("status") == "Open" and issue.get("severity") in fleet_data.SEVERITIES:
            counts = by_node.setdefault(str(issue.get("node_id")), {})
            counts[issue["severity"]] = counts.get(issue["severity"], 0) + 1
    return by_node


def issue_figures(counts: Mapping[str, int]) -> dict[str, int]:
    """A node's open issues as the figures a day's entry keeps."""
    return {
        "issues": sum(counts.values()),
        "issues_high": counts.get("High", 0),
        "issues_medium": counts.get("Medium", 0),
        "issues_low": counts.get("Low", 0),
        "issues_info": counts.get("Info", 0),
    }


def day_records(
    rows: Iterable[Mapping[str, Any]],
    reports: Iterable[Mapping[str, Any]],
    analytics: Mapping[str, Mapping[str, Any]],
    issues: Iterable[Mapping[str, Any]],
    previous: Mapping[str, Mapping[str, Any]],
    now: float,
) -> dict[str, dict[str, Any]]:
    """Each node's entry for the 24 hours ending at `now` (epoch seconds).

    `rows` are the fleet's (services.fleet.build_fleet), `reports` the nodes'
    own last reports, `analytics` the published per-node analytics keyed by
    node_ref, `issues` the fleet's issues, and `previous` the last entry each
    node has, for the day's share of its running totals.

    ``state`` is "down" for a node the server did not hear from in those 24
    hours and "ok" for one it did; how much of the day it was up is
    ``availability24h``. Whether an issue was open is not recorded here: the
    page reads that from the issues themselves. A key is left out where the
    server has nothing for it.
    """
    report_of = {r.get("node_id"): r for r in reports}
    open_by_node = open_counts(issues)

    records: dict[str, dict[str, Any]] = {}
    for row in rows:
        node_id = row.get("node_id")
        if not node_id or row.get("status") in _NOT_RECORDED or row.get("presence") == "mender_only":
            continue
        metrics = (analytics.get(str(row.get("node_ref"))) or {}).get("metrics") or {}
        report = report_of.get(node_id) or {}
        health, versions = report.get("health") or {}, report.get("versions") or {}
        last_seen, first_seen = _seconds(row.get("last_seen_at")), _seconds(row.get("first_seen_at"))
        share = _number(metrics.get("availability_24h"))
        heard = share > 0 if share is not None else last_seen is not None and last_seen >= now - DAY_S
        tracks, detections = _number(metrics.get("total_tracks")), _number(metrics.get("total_detections"))
        before = previous.get(node_id) or {}
        errors = [e for e in report.get("errors") or [] if (_seconds(e.get("at")) or 0) >= now - DAY_S]
        counts = open_by_node.get(node_id, {})
        disk = _number(health.get("disk_free_mb"))
        week = _number(metrics.get("availability_7d"))

        def day_share(total: float | None, key: str, before: Mapping[str, Any] = before) -> float | None:
            # What the running total grew by since the last entry; none where
            # there is no earlier total, or it went down (a node re-registered).
            earlier = _number(before.get(key))
            return total - earlier if total is not None and earlier is not None and total >= earlier else None

        record: dict[str, Any] = {
            "state": "ok" if heard else "down",
            "availability24h": None if share is None else round(share * 100, 1),
            "availability7d": None if week is None else round(week * 100, 1),
            "daysSinceFirstOnline": None if first_seen is None else int((now - first_seen) // DAY_S),
            "tracks": tracks,
            "detections": detections,
            "tracks_day": day_share(tracks, "tracks"),
            "detections_day": day_share(detections, "detections"),
            "avgSnr": _number(metrics.get("avg_snr")),
            "errors24h": len(errors) if report else None,
            "cpuPct": _number(health.get("cpu_pct")),
            "tempC": _number(health.get("temp_c")),
            "diskFreeGb": None if disk is None else round(disk / 1024, 1),
            **issue_figures(counts),
            "node_state": report.get("state") or None,
            "os_version": versions.get("owl_os") or None,
            "retina_node": versions.get("retina_node") or None,
        }
        records[node_id] = {key: value for key, value in record.items() if value is not None}
    return records


def _latest_entries(days: Iterable[Mapping[str, Any]], before: str) -> dict[str, Mapping[str, Any]]:
    """Each node's most recent entry from a day earlier than `before`."""
    latest: dict[str, Mapping[str, Any]] = {}
    for day in sorted(days, key=lambda d: str(d["date"])):
        if str(day["date"]) < before:
            latest.update(day["nodes"])
    return latest


def ended_day(now: datetime) -> str:
    """The UTC day that most lately ended at `now`: yesterday's date."""
    return (now.astimezone(UTC) - timedelta(days=1)).date().isoformat()


def check_issues(
    date: str,
    records: dict[str, dict[str, Any]],
    rows: Iterable[Mapping[str, Any]],
    now: float,
) -> dict[str, list[str]] | None:
    """Open, keep and close the issues the server can judge from `records`, and
    put the open issues as they then stand into the records. None, with the
    issues and the records untouched, when the check could not be made."""
    try:
        types = {node_id: entry.get("type") for node_id, entry in fleet_data.all_nodes().items()}
        last_seen = {str(row.get("node_id")): _seconds(row.get("last_seen_at")) for row in rows}
        rules = fleet_data.issues()["rules"]
        found, clear = fleet_issue_rules.assess(records, last_seen, types, rules, now)
        changed = fleet_data.apply_findings(date, found, clear, fleet_issue_rules.STANDS_FOR)
        counts = open_counts(fleet_data.issues()["issues"])
    except Exception:
        logger.exception("fleet history: the day's issues could not be checked")
        return None
    for node_id, record in records.items():
        record.update(issue_figures(counts.get(node_id, {})))
    return changed


async def record(session: AsyncSession, now: datetime, date: str | None = None, check: bool = False) -> dict[str, Any]:
    """Write the fleet's entries for `date` into the history and return the day.

    `date` defaults to the UTC day that ended most lately at `now`. The figures
    are the server's as they stand at `now`, whatever the date: recording a
    day long after it ended would describe now, not then, so only the
    scheduled task and a deliberate ask do it.

    With `check`, the day's issues are checked first (``check_issues``), so the
    entries count the issues as the check left them. A check that fails does
    not stop the record.
    """
    date = date or ended_day(now)
    fleet = await build_fleet(session, now)
    reports = await all_reports(session)
    try:
        analytics = orjson.loads(state.latest_analytics_bytes or b"{}").get("nodes") or {}
    except orjson.JSONDecodeError:
        logger.warning("fleet history: the published analytics could not be read; recording without them")
        analytics = {}
    issues = fleet_data.issues()["issues"]
    previous = _latest_entries(fleet_data.history()["days"], date)
    records = day_records(fleet["rows"], reports, analytics, issues, previous, now.timestamp())
    if check:
        changed = check_issues(date, records, fleet["rows"], now.timestamp())
        if changed is not None:
            logger.info(
                "fleet issues: %s checked, %d opened, %d closed, %d still open",
                date,
                len(changed["opened"]),
                len(changed["closed"]),
                len(changed["seen"]),
            )
    return fleet_data.record_day(date, records, now.astimezone(UTC).isoformat(timespec="seconds"))
