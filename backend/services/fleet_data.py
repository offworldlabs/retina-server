"""What an operator knows about a node that no system reports: its name, who
runs it, how to reach them, what kind of site it is.

Kept in one JSON file in the runtime directory, not in the database: it is the
admin console's own notebook, nothing else reads it, and nothing in the
registry, the claims or the Mender mirror is touched by an edit here. The Fleet
Data page shows these fields beside what the server measures.

The file is ``{"nodes": {node_id: {field: text, ..., "updated_at": epoch,
"updated_by": address}}}``. A field that was never set, or was cleared, is
absent, and a node with no field left has no entry.
"""

import json
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from core.runtime_config import runtime_path, write_runtime_file

FILE_NAME = "fleet_data.json"

# What a site is to the fleet, as the weekly check-in workbook words it.
# "Retired" is a node no longer counted or shown unless asked for; nothing on
# the server is removed by it.
NODE_TYPES = ("Field Test", "Customer", "Lab", "External", "TBD", "Retired")

# Each field and the longest text it takes. Everything is kept as text, the
# two numbers included, so the file reads the same whatever wrote it.
FIELDS: dict[str, int] = {
    "system_name": 120,
    "owner": 120,
    "contact": 200,
    "type": 20,
    "note": 1000,
    # What the node is and where it sits, none of which the node reports.
    "connection": 40,
    "ram_gb": 12,
    "est_power_w": 12,
    "country": 80,
    "state": 80,
    "city": 120,
}

# The fields that hold a number: a size in gigabytes, a draw in watts.
NUMBERS = ("ram_gb", "est_power_w")

# A node_id as the registry and Mender spell one. The id is a key in a file,
# never a path, but one that could not be an id is refused all the same.
NODE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

_lock = threading.Lock()


class FleetDataUnreadable(Exception):
    """The file is on disk and is not what this module wrote. Nothing is
    served from it and nothing is written over it, so a hand edit gone wrong
    can be put right rather than lost."""


def _read() -> dict[str, dict[str, Any]]:
    path = runtime_path(FILE_NAME)
    if not path.exists():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        nodes = document["nodes"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise FleetDataUnreadable(str(error)) from error
    if not isinstance(nodes, dict) or not all(isinstance(entry, dict) for entry in nodes.values()):
        raise FleetDataUnreadable("nodes is not a mapping of entries")
    return nodes


def all_nodes() -> dict[str, dict[str, Any]]:
    """Every node's entry, keyed by node_id."""
    with _lock:
        return _read()


def clean(fields: dict[str, str | None]) -> dict[str, str | None]:
    """`fields` with each text trimmed and an empty one as None, which clears
    it. Raises ValueError for a field this module does not keep, one too long,
    a type that is not one of NODE_TYPES, or a number that is not one."""
    cleaned: dict[str, str | None] = {}
    for name, value in fields.items():
        if name not in FIELDS:
            raise ValueError(f"{name} is not a field")
        text = (value or "").strip()
        if len(text) > FIELDS[name]:
            raise ValueError(f"{name} is longer than {FIELDS[name]} characters")
        if name == "type" and text and text not in NODE_TYPES:
            raise ValueError(f"type must be one of {', '.join(NODE_TYPES)}")
        if name in NUMBERS and text and not _is_amount(text):
            raise ValueError(f"{name} must be a number, zero or more")
        cleaned[name] = text or None
    return cleaned


def _is_amount(text: str) -> bool:
    """Whether `text` is a plain number of zero or more: 4, 7.5, 0."""
    return re.fullmatch(r"[0-9]+(\.[0-9]+)?", text) is not None


def update_node(node_id: str, fields: dict[str, str | None], updated_by: str | None) -> dict[str, Any] | None:
    """Set the fields given on one node and leave its others as they are.

    Returns the node's entry afterwards, or None when no field is left and the
    entry is gone. Raises ValueError for an id or a field that is refused, and
    FleetDataUnreadable rather than write over a file it cannot read.
    """
    if not NODE_ID.match(node_id):
        raise ValueError("node_id is not a node id")
    changes = clean(fields)
    with _lock:
        nodes = _read()
        type_before = nodes.get(node_id, {}).get("type")
        entry = {name: value for name, value in nodes.get(node_id, {}).items() if name in FIELDS}
        for name, value in changes.items():
            if value is None:
                entry.pop(name, None)
            else:
                entry[name] = value
        if entry:
            entry["updated_at"] = time.time()
            entry["updated_by"] = updated_by
            nodes[node_id] = entry
        else:
            nodes.pop(node_id, None)
        path = runtime_path(FILE_NAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_runtime_file(path, json.dumps({"nodes": nodes}, indent=2, sort_keys=True))
        type_now = entry.get("type")
        if type_now != type_before and type_now != "Retired":
            # The node's issues are rated as its type has them, the past ones
            # too: held to Low for a lab, given back what they were for any
            # other. A node retired keeps the ratings it went out with. The
            # type is saved whether or not this can be done: an issues file
            # that cannot be read is left for whoever reads it next.
            try:
                _rerate_for_type(node_id, type_now == LAB)
            except FleetDataUnreadable:
                pass
        return nodes.get(node_id)


# ── History ──────────────────────────────────────────────────────────────────
# One record per node per day, for the Fleet Visualization page: what state the
# node was in and whatever figures were known for it that day. A second file
# beside the first, in the shape
# ``{"releases": [{"date", "label"}], "days": [{"date", "nodes": {node_id: {...}}}]}``,
# with an optional ``"first_online": {node_id: date}`` for the day each node was
# first brought up, where that is known from before the server first heard it.

HISTORY_FILE_NAME = "fleet_history.json"


def _checked_history(document: Any) -> dict[str, Any]:
    """`document` as a history, or FleetDataUnreadable where it is not one."""
    try:
        releases, days = document["releases"], document["days"]
    except (KeyError, TypeError) as error:
        raise FleetDataUnreadable(str(error)) from error
    if not isinstance(releases, list) or not isinstance(days, list):
        raise FleetDataUnreadable("releases and days are not lists")
    if not all(isinstance(day, dict) and isinstance(day.get("nodes"), dict) and "date" in day for day in days):
        raise FleetDataUnreadable("a day is not a date with its nodes")
    first_online = document.get("first_online", {})
    if not isinstance(first_online, dict):
        raise FleetDataUnreadable("first_online is not a mapping")
    return {"releases": releases, "days": days, "first_online": first_online}


def _read_history() -> dict[str, Any]:
    path = runtime_path(HISTORY_FILE_NAME)
    if not path.exists():
        return {"releases": [], "days": [], "first_online": {}}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise FleetDataUnreadable(str(error)) from error
    return _checked_history(document)


def history() -> dict[str, Any]:
    """The recorded days, oldest first, with the fleet-wide releases to mark
    among them. Empty before anything is recorded. Raises FleetDataUnreadable
    for a file that is not in that shape."""
    with _lock:
        return _read_history()


def record_day(date: str, nodes: dict[str, dict[str, Any]], recorded_at: str | None = None) -> dict[str, Any]:
    """Write one day's records into the history, keeping every other day.

    `date` is a UTC day, YYYY-MM-DD. A node already on that day keeps what it
    had under any key the new record does not carry, so a figure written by
    hand or by the fleet check survives the daily record. `recorded_at`,
    where given, is kept on the day as when it was last written. Returns the
    day as kept. Raises FleetDataUnreadable rather than write over a file it cannot
    read.
    """
    with _lock:
        document = _read_history()
        day = next((d for d in document["days"] if d["date"] == date), None)
        if day is None:
            day = {"date": date, "nodes": {}}
            document["days"].append(day)
            document["days"].sort(key=lambda d: str(d["date"]))
        for node_id, record in nodes.items():
            day["nodes"][node_id] = {**day["nodes"].get(node_id, {}), **record}
        if recorded_at:
            day["recorded_at"] = recorded_at
        write_runtime_file(runtime_path(HISTORY_FILE_NAME), json.dumps(document, separators=(",", ":"), sort_keys=True))
        return day


def import_history(document: Any) -> dict[str, int]:
    """Lay a history kept elsewhere under the one on file, and return how many
    days were added and how many were already there.

    For bringing in the days from before the server kept its own record. A day
    the file does not have is added whole. On a day it does have, what the
    server recorded stays and the upload only fills in nodes and figures the
    day lacks. Releases are added where the file has none of that date and
    label, and a node's first day online where the file has none for it.

    Raises ValueError for a document that is not a history, with nothing
    written, and FleetDataUnreadable rather than write over a file it cannot
    read.
    """
    try:
        upload = _checked_history(document)
    except FleetDataUnreadable as error:
        raise ValueError(str(error)) from error
    for day in upload["days"]:
        if not isinstance(day["date"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day["date"]):
            raise ValueError("a day's date is not YYYY-MM-DD")
        if not all(isinstance(entry, dict) for entry in day["nodes"].values()):
            raise ValueError("a node's entry is not a mapping")
    with _lock:
        kept = _read_history()
        days = {str(day["date"]): day for day in kept["days"]}
        added = merged = 0
        for day in upload["days"]:
            mine = days.get(day["date"])
            if mine is None:
                days[day["date"]] = {**day, "nodes": dict(day["nodes"])}
                added += 1
                continue
            merged += 1
            for node_id, entry in day["nodes"].items():
                mine["nodes"][node_id] = {**entry, **mine["nodes"].get(node_id, {})}
        releases = list(kept["releases"])
        seen = {(r.get("date"), r.get("label")) for r in releases if isinstance(r, dict)}
        releases += [
            r for r in upload["releases"] if isinstance(r, dict) and (r.get("date"), r.get("label")) not in seen
        ]
        releases.sort(key=lambda r: str(r.get("date")) if isinstance(r, dict) else "")
        result = {
            "releases": releases,
            "days": [days[date] for date in sorted(days)],
            "first_online": {**upload["first_online"], **kept["first_online"]},
        }
        path = runtime_path(HISTORY_FILE_NAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_runtime_file(path, json.dumps(result, separators=(",", ":"), sort_keys=True))
        return {"days_added": added, "days_merged": merged}


def recorded_dates() -> set[str]:
    """The days the history has a record for."""
    return {str(day["date"]) for day in history()["days"]}


# ── Issues ───────────────────────────────────────────────────────────────────
#
# What went wrong on each node and what was done about it, as the fleet check
# writes it down. The file is
# ``{"issues": [{"id", "node_id", "issue", "severity", "status", "occurred", ...}]}``,
# one record for each time an issue ran on a node, from the day it occurred to
# the day it was closed or last seen. An operator may set a few things on a
# record (ISSUE_FIELDS); the rest is the check's.

ISSUES_FILE_NAME = "fleet_issues.json"

SEVERITIES = ("High", "Medium", "Low", "Info")
# "Needs Followup" is an open issue someone has marked to come back to. It is
# open wherever that is asked, and only an operator moves it on: neither the
# daily check nor a fleet check's run reopens or closes it.
NEEDS_FOLLOWUP = "Needs Followup"
STATUSES = ("Open", "Closed", NEEDS_FOLLOWUP)
OPEN_STATUSES = ("Open", NEEDS_FOLLOWUP)

# A lab system is ours to break, so nothing on one rates above this.
LAB = "Lab"
LAB_CAP = "Low"


def is_open(issue: Mapping[str, Any]) -> bool:
    """Whether the issue is still running: open, or open and marked to follow up."""
    return issue.get("status") in OPEN_STATUSES


def _hand_rated(issue: Mapping[str, Any]) -> bool:
    """Whether the severity is one an operator set, which no rule rates again:
    marked so when it was set, or, for one set before that was kept, no longer
    what the daily check last gave it."""
    if issue.get("severity_by_hand"):
        return True
    rated = issue.get("auto_severity")
    return rated is not None and issue.get("severity") != rated


def _cap_for_lab(issue: dict[str, Any]) -> bool:
    """Hold the issue to what a lab system's may rate, keeping what it was
    beside it (``uncapped_severity``) so it can be given back. True if that
    changed it. One an operator rated is left alone."""
    severity = issue.get("severity")
    if _hand_rated(issue) or severity not in SEVERITIES:
        return False
    if SEVERITIES.index(severity) >= SEVERITIES.index(LAB_CAP):
        return False
    issue["uncapped_severity"] = severity
    issue["severity"] = LAB_CAP
    if issue.get("auto_severity") == severity:
        issue["auto_severity"] = LAB_CAP
    return True


def _uncap(issue: dict[str, Any]) -> bool:
    """Give the issue back the severity it had before a lab's cap held it.
    True if that changed it. One an operator has rated since is left alone."""
    uncapped = issue.pop("uncapped_severity", None)
    if uncapped not in SEVERITIES:
        return uncapped is not None
    if not _hand_rated(issue) and issue.get("severity") == LAB_CAP:
        if issue.get("auto_severity") == LAB_CAP:
            issue["auto_severity"] = uncapped
        issue["severity"] = uncapped
    return True


# What an operator may set on an issue. "known" marks one that is understood
# and not ours to chase: the node's days under it read as expected, not as an
# outage.
ISSUE_FIELDS = ("follow_up", "severity", "status", "known")
FOLLOW_UP_MAX_CHARS = 1000

# An issue the fleet check wrote once someone had reviewed it carries this
# before its kind: "Acknowledged: Offline" is the node's Offline issue.
ACKNOWLEDGED = "Acknowledged: "

# The lists the issues file holds. Only "issues" has to be there.
ISSUE_LISTS = ("issues", "rules", "levels", "categories")


def _read_issues() -> dict[str, list[dict[str, Any]]]:
    """The file as ``{"issues": [...], "rules": [...], "levels": [...],
    "categories": [...]}``. The last three are for the page to show and are
    never applied here: "rules" is what whoever wrote the issues did to them
    for particular systems, "levels" what each severity means, and
    "categories" every kind of issue with the severity it is given."""
    path = runtime_path(ISSUES_FILE_NAME)
    if not path.exists():
        return {name: [] for name in ISSUE_LISTS}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        lists = {name: document["issues"] if name == "issues" else document.get(name, []) for name in ISSUE_LISTS}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise FleetDataUnreadable(str(error)) from error
    for name, entries in lists.items():
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise FleetDataUnreadable(f"{name} is not a list of entries")
    return lists


def issues() -> dict[str, Any]:
    """The recorded issues and the rules they were written under, as the file
    has them. Empty before anything is recorded. Raises FleetDataUnreadable
    for a file that is not in that shape."""
    with _lock:
        return _read_issues()


def _clean_issue(fields: dict[str, Any]) -> dict[str, Any]:
    """`fields` as they are kept: text trimmed, an empty follow-up and a known
    of False as None, which clears them. Raises ValueError for a field that
    cannot be set or a value it does not take."""
    cleaned: dict[str, Any] = {}
    for name, value in fields.items():
        if name not in ISSUE_FIELDS:
            raise ValueError(f"{name} is not a field that can be set")
        if name == "known":
            if not isinstance(value, bool):
                raise ValueError("known must be true or false")
            cleaned[name] = True if value else None
            continue
        text = (value or "").strip() if isinstance(value, str) or value is None else None
        if text is None:
            raise ValueError(f"{name} must be text")
        if name == "follow_up" and len(text) > FOLLOW_UP_MAX_CHARS:
            raise ValueError(f"follow_up is longer than {FOLLOW_UP_MAX_CHARS} characters")
        if name == "severity" and text not in SEVERITIES:
            raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}")
        if name == "status" and text not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        cleaned[name] = text or None
    return cleaned


def update_issue(issue_id: str, fields: dict[str, Any], updated_by: str | None) -> dict[str, Any]:
    """Set the follow-up note, the severity, the status or the known mark on
    one issue and leave the rest.

    Returns the issue afterwards. An empty follow-up clears it. Closing an
    issue dates it closed today unless it already has a date, and opening it
    again, or marking it to follow up, takes the date away. A severity set
    here is the operator's from then on. Raises ValueError for a field or a value that
    is refused, LookupError for an id no issue has, and FleetDataUnreadable
    rather than write over a file it cannot read.
    """
    changes = _clean_issue(fields)
    with _lock:
        document = _read_issues()
        issue = next((i for i in document["issues"] if i.get("id") == issue_id), None)
        if issue is None:
            raise LookupError(issue_id)
        for name, value in changes.items():
            if value is None:
                issue.pop(name, None)
            else:
                issue[name] = value
        if "severity" in changes:
            # An operator's rating stands: no rule rates the issue again, and
            # what a lab's cap was keeping for it is let go.
            issue["severity_by_hand"] = True
            issue.pop("uncapped_severity", None)
        if changes.get("status") == "Closed":
            issue.setdefault("closed_on", time.strftime("%Y-%m-%d", time.gmtime()))
        elif changes.get("status") in OPEN_STATUSES:
            issue.pop("closed_on", None)
        issue["updated_at"] = time.time()
        issue["updated_by"] = updated_by
        path = runtime_path(ISSUES_FILE_NAME)
        write_runtime_file(path, json.dumps(document, indent=2, sort_keys=True))
        return issue


def _kind(issue: dict[str, Any]) -> str:
    name = str(issue.get("issue") or "")
    return name[len(ACKNOWLEDGED) :] if name.startswith(ACKNOWLEDGED) else name


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def apply_findings(
    date: str,
    found: dict[tuple[str, str], Any],
    clear: set[tuple[str, str]],
    stands_for: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, list[str]]:
    """Bring the issues in line with a day's check and return what changed.

    `found` is what the check found, by (node_id, kind), each with a
    ``severity``, a ``detail`` and ``known``; `clear` the (node_id, kind)
    pairs it judged not to be wrong. `date` is the UTC day checked.
    `stands_for` names kinds of issue the check does not write itself that are
    the same trouble as some it does: an open one is kept going by a finding
    of any of its kinds instead of a second issue being opened beside it, and
    is closed once all of them are clear.

    A finding with an open issue keeps it going: its last-seen day and detail
    are brought up to date. One without opens a new issue. An open issue judged
    clear is closed on `date`, unless it is marked to follow up, which only an
    operator closes. Every other issue is left as it is, a kind the check does
    not judge and one it could not judge that day included.

    The severity is the check's until someone sets it by hand: each issue
    keeps the check's own rating beside it (``auto_severity``), and one whose
    severity no longer matches that is the hand's and is not rated again. The
    follow-up and the known mark are never touched once the issue is open.

    Returns ``{"opened": [ids], "closed": [ids], "seen": [ids]}``. Raises
    FleetDataUnreadable rather than write over a file it cannot read.
    """
    with _lock:
        document = _read_issues()
        open_issues = {(str(i.get("node_id")), _kind(i)): i for i in document["issues"] if is_open(i)}
        ids = {i.get("id") for i in document["issues"]}
        changed: dict[str, list[str]] = {"opened": [], "closed": [], "seen": []}

        for (node_id, kind), finding in sorted(found.items()):
            issue = open_issues.get((node_id, kind))
            for other, kinds in (stands_for or {}).items():
                if issue is None and kind in kinds:
                    issue = open_issues.get((node_id, other))
            if issue is None:
                issue_id = base = f"{node_id}-{_slug(kind)}-{date}"
                count = 1
                while issue_id in ids:
                    count += 1
                    issue_id = f"{base}-{count}"
                ids.add(issue_id)
                issue = {
                    "id": issue_id,
                    "node_id": node_id,
                    "issue": kind,
                    "status": "Open",
                    "severity": finding.severity,
                    "auto_severity": finding.severity,
                    "created": date,
                    "occurred": date,
                    "source": "server",
                }
                if finding.known:
                    issue["known"] = True
                if getattr(finding, "uncapped", None):
                    issue["uncapped_severity"] = finding.uncapped
                document["issues"].append(issue)
                changed["opened"].append(issue_id)
            else:
                rated = issue.get("auto_severity")
                mine = False
                if rated is None:
                    # Written by the fleet check. Where it agrees with this
                    # check the rating is taken over; where it does not, the
                    # severity is treated as set by hand.
                    if issue.get("severity") == finding.severity:
                        issue["auto_severity"] = finding.severity
                        mine = True
                else:
                    if issue.get("severity") == rated and not issue.get("severity_by_hand"):
                        issue["severity"] = finding.severity
                        mine = True
                    issue["auto_severity"] = finding.severity
                if mine:
                    # What a lab's cap is keeping back, for the day the node
                    # is no longer a lab.
                    if getattr(finding, "uncapped", None):
                        issue["uncapped_severity"] = finding.uncapped
                    else:
                        issue.pop("uncapped_severity", None)
                changed["seen"].append(str(issue.get("id")))
            issue["detail"] = finding.detail
            issue["last_seen"] = max(str(issue.get("last_seen") or ""), date)

        cleared = {pair for pair in clear if pair not in found}
        for (node_id, kind), issue in sorted(open_issues.items()):
            kinds = (stands_for or {}).get(kind, (kind,))
            # One marked to follow up is the operator's to close.
            if issue.get("status") == NEEDS_FOLLOWUP:
                continue
            if all((node_id, each) in cleared for each in kinds):
                issue["status"] = "Closed"
                issue["closed_on"] = date
                changed["closed"].append(str(issue.get("id")))

        if changed["opened"] or changed["closed"] or changed["seen"]:
            path = runtime_path(ISSUES_FILE_NAME)
            path.parent.mkdir(parents=True, exist_ok=True)
            write_runtime_file(path, json.dumps(document, indent=2, sort_keys=True))
        return changed


def _running_at_end_of(issue: Mapping[str, Any], date: str) -> bool:
    """Whether the issue was still open when the UTC day `date` ended."""
    occurred = issue.get("occurred") or issue.get("created")
    if not isinstance(occurred, str) or occurred > date:
        return False
    if is_open(issue):
        return True
    ended = issue.get("closed_on") or issue.get("last_seen")
    return isinstance(ended, str) and ended > date


def _rerate_for_type(node_id: str, lab: bool) -> dict[str, int]:
    """Rate a node's issues as its type has them, after the type changed to
    or from a lab. Called with the lock held.

    Every issue of the node is taken, closed ones too, so the days they ran
    read as the type now has them: held to Low for a lab, and given back what
    they were before for anything else. One an operator rated is left alone.
    An issue rated under the cap by something that kept no other rating for
    it has nothing to be given back and stays as it is until it is next rated.

    The history keeps how many issues each node had open at each severity on
    each day. Those counts are moved to match, on the days where the issues on
    file still add up to the day's total; a day they do not account for is
    left as it was recorded.

    Returns ``{"issues", "days"}``, how many of each were changed.
    """
    document = _read_issues()
    mine = [issue for issue in document["issues"] if issue.get("node_id") == node_id]
    rerated = sum(1 for issue in mine if (_cap_for_lab(issue) if lab else _uncap(issue)))
    if not rerated:
        return {"issues": 0, "days": 0}
    path = runtime_path(ISSUES_FILE_NAME)
    write_runtime_file(path, json.dumps(document, indent=2, sort_keys=True))

    days = 0
    kept = _read_history()
    keys = {"High": "issues_high", "Medium": "issues_medium", "Low": "issues_low", "Info": "issues_info"}
    for day in kept["days"]:
        record = day["nodes"].get(node_id)
        if not isinstance(record, dict) or not all(isinstance(record.get(key), int) for key in keys.values()):
            continue
        counts: dict[str, int] = dict.fromkeys(SEVERITIES, 0)
        for issue in mine:
            if issue.get("severity") in counts and _running_at_end_of(issue, str(day["date"])):
                counts[issue["severity"]] += 1
        now = {key: counts[severity] for severity, key in keys.items()}
        if sum(now.values()) != sum(record[key] for key in keys.values()) or all(
            record[k] == v for k, v in now.items()
        ):
            continue
        record.update(now)
        days += 1
    if days:
        write_runtime_file(runtime_path(HISTORY_FILE_NAME), json.dumps(kept, separators=(",", ":"), sort_keys=True))
    return {"issues": rerated, "days": days}


def import_issues(document: Any) -> dict[str, int]:
    """Bring issues kept elsewhere into the file, with the lists that go with
    them, and return how many were added, already there, and replaced.

    For bringing in the fleet check's issues from before the server checked
    its own. An uploaded issue whose id is on file is left as the file has it,
    edits and all. One that is not is added. Where an added issue is open and
    the daily check has itself opened one of the same kind on the same node,
    the check's is taken out: the uploaded one is the same trouble with its
    history. The rules, levels and categories on file are replaced by the
    upload's where it brings any.

    Raises ValueError for a document that is not a set of issues, with nothing
    written, and FleetDataUnreadable rather than write over a file it cannot
    read.
    """
    if not isinstance(document, dict) or not isinstance(document.get("issues"), list):
        raise ValueError("issues is not a list")
    for name in ISSUE_LISTS:
        entries = document.get(name, [])
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise ValueError(f"{name} is not a list of entries")
    for issue in document["issues"]:
        if not all(isinstance(issue.get(key), str) and issue[key] for key in ("id", "node_id", "issue")):
            raise ValueError("an issue has no id, node_id or issue")
        if issue.get("severity") not in (None, *SEVERITIES):
            raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}")
        if issue.get("status") not in (None, *STATUSES):
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    with _lock:
        kept = _read_issues()
        ids = {issue.get("id") for issue in kept["issues"]}
        new = [issue for issue in document["issues"] if issue["id"] not in ids]
        opened = {(issue["node_id"], _kind(issue)) for issue in new if is_open(issue)}
        stay = [
            issue
            for issue in kept["issues"]
            if not (
                issue.get("source") == "server"
                and is_open(issue)
                and (str(issue.get("node_id")), _kind(issue)) in opened
            )
        ]
        result = {"issues": stay + new}
        for name in ISSUE_LISTS[1:]:
            result[name] = document.get(name) or kept[name]
        path = runtime_path(ISSUES_FILE_NAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_runtime_file(path, json.dumps(result, indent=2, sort_keys=True))
        return {
            "added": len(new),
            "already_there": len(document["issues"]) - len(new),
            "replaced": len(kept["issues"]) - len(stay),
        }


def sync_check(document: Any, servers: Callable[[str, str], bool]) -> dict[str, int]:
    """Bring the issues in line with a fleet check's, and return what changed.

    The fleet check is run outside the server, against Mender and Cloudflare,
    and finds what the server cannot. `document` is one run of it: ``date``
    (the UTC day of the run) and ``issues``, every issue it has open, each
    with ``node_id``, ``issue`` and ``severity``, and where it has them
    ``known``, ``detail``, ``follow_up`` and ``occurred``. It may bring
    ``rules``, ``levels`` and ``categories``, which then replace those on file.

    `servers(node_id, kind)` says whether the server judges that kind of issue
    on that node itself. Those are left to the daily check, both ways: the
    fleet check's are not taken, and the file's are not closed.

    For the rest, the run is the whole truth. An issue it has that is open on
    file keeps going: its last-seen day and detail are brought up to date,
    and its severity and known mark taken from the run unless someone has
    edited the issue on the page, whose edits stand. A follow-up is taken only
    where the file has none. One not on file is opened. One open on file that
    the run no longer has is closed on its date, unless it is marked to follow
    up, which only an operator closes. A lab system's are held to Low, as the
    daily check holds its own.

    Returns ``{"opened", "kept", "closed", "left"}``, left being the run's
    issues that are the server's to judge. Raises ValueError for a document
    that is not a run or has no issues, with nothing written, and
    FleetDataUnreadable rather than write over a file it cannot read.
    """
    if not isinstance(document, dict):
        raise ValueError("not a fleet check run")
    date, items = document.get("date"), document.get("issues")
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ValueError("date is not YYYY-MM-DD")
    if not isinstance(items, list) or not items:
        raise ValueError("the run has no issues: an empty run would close every issue it owns")
    for name in ISSUE_LISTS[1:]:
        entries = document.get(name, [])
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise ValueError(f"{name} is not a list of entries")
    for item in items:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(k), str) and item[k] for k in ("node_id", "issue")
        ):
            raise ValueError("an issue has no node_id or issue")
        if item.get("severity") not in SEVERITIES:
            raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}")
        if item.get("status", "Open") != "Open":
            raise ValueError("a run holds open issues only")

    with _lock:
        kept = _read_issues()
        open_issues = {(str(i.get("node_id")), _kind(i)): i for i in kept["issues"] if is_open(i)}
        ids = {i.get("id") for i in kept["issues"]}
        result = {"opened": 0, "kept": 0, "closed": 0, "left": 0}
        try:
            labs = {node_id for node_id, entry in _read().items() if entry.get("type") == LAB}
        except FleetDataUnreadable:
            labs = set()
        seen: set[tuple[str, str]] = set()

        for item in items:
            key = (item["node_id"], _kind(item))
            if servers(*key):
                result["left"] += 1
                continue
            if key in seen:
                continue
            seen.add(key)
            issue = open_issues.get(key)
            if issue is None:
                occurred = item["occurred"] if isinstance(item.get("occurred"), str) and item["occurred"] else date
                issue_id = base = f"{item['node_id']}-{_slug(item['issue'])}-{occurred}"
                count = 1
                while issue_id in ids:
                    count += 1
                    issue_id = f"{base}-{count}"
                ids.add(issue_id)
                issue = {
                    "id": issue_id,
                    "node_id": item["node_id"],
                    "issue": item["issue"],
                    "status": "Open",
                    "severity": item["severity"],
                    "created": date,
                    "occurred": occurred,
                    "source": "check",
                }
                if item.get("known") is True:
                    issue["known"] = True
                if item["node_id"] in labs:
                    _cap_for_lab(issue)
                kept["issues"].append(issue)
                result["opened"] += 1
            else:
                if not issue.get("updated_by"):
                    issue["severity"] = item["severity"]
                    issue.pop("uncapped_severity", None)
                    if item["node_id"] in labs:
                        _cap_for_lab(issue)
                    if item.get("known") is True:
                        issue["known"] = True
                    else:
                        issue.pop("known", None)
                result["kept"] += 1
            if isinstance(item.get("detail"), str) and item["detail"]:
                issue["detail"] = item["detail"]
            if isinstance(item.get("follow_up"), str) and item["follow_up"] and not issue.get("follow_up"):
                issue["follow_up"] = item["follow_up"]
            issue["last_seen"] = max(str(issue.get("last_seen") or ""), date)

        for key, issue in open_issues.items():
            # One marked to follow up is the operator's to close.
            if key not in seen and not servers(*key) and issue.get("status") != NEEDS_FOLLOWUP:
                issue["status"] = "Closed"
                issue["closed_on"] = date
                result["closed"] += 1

        for name in ISSUE_LISTS[1:]:
            kept[name] = document.get(name) or kept[name]
        path = runtime_path(ISSUES_FILE_NAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_runtime_file(path, json.dumps(kept, indent=2, sort_keys=True))
        return result
