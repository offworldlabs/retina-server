"""The fleet's daily record: one entry per node per UTC day, for Fleet Visualization.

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
from services import fleet_data, fleet_issue_rules, radio_share
from services.fleet import build_fleet
from services.node_report_store import ERRORS_KEPT, all_reports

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


def _grown(total: float | None, before: Any) -> float | None:
    """What a running total grew by since the entry before; none where there is
    no earlier total, or it went down (a node re-registered)."""
    earlier = _number(before)
    return total - earlier if total is not None and earlier is not None and total >= earlier else None


def open_counts(issues: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """How many issues each node has open at each severity."""
    by_node: dict[str, dict[str, int]] = {}
    for issue in issues:
        if fleet_data.is_open(issue) and issue.get("severity") in fleet_data.SEVERITIES:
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
    since: float | None = None,
    so_far: Mapping[str, Mapping[str, Any]] | None = None,
    radio: Mapping[str, float | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Each node's entry for the 24 hours ending at `now` (epoch seconds).

    `rows` are the fleet's (services.fleet.build_fleet), `reports` the nodes'
    own last reports, `analytics` the published per-node analytics keyed by
    node_ref, `issues` the fleet's issues, and `previous` the last entry each
    node has, for the day's share of its running totals. `so_far` is the entry
    each node already has for this day and `since` when that was written (or
    when the day began), for the day's count of errors. `radio` is the share of
    its radio's data each node processed on this day (services.radio_share).

    ``state`` is "down" for a node the server did not hear from in those 24
    hours and "ok" for one it did, whether or not it sent any data; how much
    of the day its data arrived is ``availability24h``.

    ``errors_day`` is the errors the node reported in the day, added up write
    by write, since the server holds only each node's last few. Where a write
    found every one it holds to be new, more may have come and gone between
    writes, and ``errors_day_floor`` marks the count as a least. Whether an issue was open is not recorded here: the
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
        # Heard from is the node checking in, not its data arriving: one that
        # checks in and sends nothing is up, with a day of no output.
        heard = last_seen >= now - DAY_S if last_seen is not None else bool(share)
        tracks, detections = _number(metrics.get("total_tracks")), _number(metrics.get("total_detections"))
        before = previous.get(node_id) or {}
        times = [_seconds(e.get("at")) or 0.0 for e in report.get("errors") or []]
        errors = [at for at in times if at >= now - DAY_S]
        already = (so_far or {}).get(node_id) or {}
        start = now if since is None else since
        fresh = sum(1 for at in times if start < at <= now)
        errors_day = None if since is None or not report else int(_number(already.get("errors_day")) or 0) + fresh
        # Every error held being new means the list turned over since the last write.
        floor = bool(already.get("errors_day_floor")) or (len(times) >= ERRORS_KEPT and fresh == len(times))
        counts = open_by_node.get(node_id, {})
        disk = _number(health.get("disk_free_mb"))
        week = _number(metrics.get("availability_7d"))
        processed = (radio or {}).get(node_id)

        record: dict[str, Any] = {
            "state": "ok" if heard else "down",
            "availability24h": None if share is None else round(share * 100, 1),
            "availability7d": None if week is None else round(week * 100, 1),
            "radioShare24h": None if processed is None else round(processed * 100, 1),
            "daysSinceFirstOnline": None if first_seen is None else int((now - first_seen) // DAY_S),
            "tracks": tracks,
            "detections": detections,
            "tracks_day": _grown(tracks, before.get("tracks")),
            "detections_day": _grown(detections, before.get("detections")),
            "avgSnr": _number(metrics.get("avg_snr")),
            "errors24h": len(errors) if report else None,
            "errors_day": errors_day,
            "errors_day_floor": 1 if floor and errors_day is not None else None,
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
        usual = fleet_issue_rules.usual_radio_shares(fleet_data.history()["days"], date)
        found, clear = fleet_issue_rules.assess(records, last_seen, types, rules, now, usual)
        changed = fleet_data.apply_findings(date, found, clear, fleet_issue_rules.STANDS_FOR)
        counts = open_counts(fleet_data.issues()["issues"])
    except Exception:
        logger.exception("fleet history: the day's issues could not be checked")
        return None
    for node_id, record in records.items():
        record.update(issue_figures(counts.get(node_id, {})))
        if (node_id, fleet_issue_rules.RADIO_LOSS) in found:
            record["radio_loss"] = 1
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
    days = fleet_data.history()["days"]
    previous = _latest_entries(days, date)
    today = next((day for day in days if day.get("date") == date), None) or {}
    start = datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp()
    # The day's errors are counted from its last write, or from its start.
    since = _seconds(today.get("recorded_at")) or start
    # The day's own hours, not the last 24: a day the node was off would keep the
    # figure of the day before, and count it again towards what is usual.
    radio = {row["node_id"]: radio_share.share(row["node_id"], int(start // 3600)) for row in fleet["rows"]}
    records = day_records(
        fleet["rows"], reports, analytics, issues, previous, now.timestamp(), since, today.get("nodes") or {}, radio
    )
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
