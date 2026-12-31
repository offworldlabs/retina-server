// The fleet's issues: what went wrong on each node and the follow-up to it, as
// the fleet check wrote it down. Pure reads over what the server returns.

export const SEVERITIES = ["High", "Medium", "Low", "Info"] as const;

export interface FleetIssue {
  id: string;
  /** A node's id, or "(fleet)" for an issue that is the whole fleet's. */
  node_id: string;
  issue: string;
  severity?: string;
  /** "Open", "Closed", or "Needs Followup": open, and marked to come back to. */
  status?: string;
  detail?: string;
  follow_up?: string;
  /** Understood and not ours to chase: the node's days under it read as
   *  expected on the uptime grid, not as an outage. */
  known?: boolean;
  /** The check that first wrote it down. Every date is a UTC day, YYYY-MM-DD. */
  created?: string;
  occurred?: string;
  closed_on?: string;
  last_seen?: string;
}

/** What can be set on an issue from the page. */
export interface IssueEdit {
  follow_up?: string;
  severity?: string;
  status?: string;
  known?: boolean;
}

/** Something whoever wrote the issues did to them for particular systems:
 *  said here so it can be read on the page, never applied by it. */
export interface IssueRule {
  rule: string;
  /** The kind of system it holds for, in words, where it is not named ones. */
  scope?: string;
  /** The nodes it holds for, by id. */
  nodes?: string[];
}

/** What a severity means. */
export interface SeverityLevel {
  severity: string;
  meaning: string;
}

/** One kind of issue and how it is rated: for most systems, and for a lab. */
export interface IssueCategory {
  issue: string;
  severity: string;
  lab?: string;
  /** What sets it off. */
  when?: string;
  /** Why it matters, or what to do about it. */
  why?: string;
}

export interface FleetIssues {
  issues: FleetIssue[];
  rules?: IssueRule[];
  levels?: SeverityLevel[];
  categories?: IssueCategory[];
}

/** An issue open and marked to come back to. It is open wherever that is
 *  asked, and only an operator moves it on. */
export const NEEDS_FOLLOWUP = "Needs Followup";

/** Whether the issue is still running: open, or open and marked to follow up. */
export const isOpen = (issue: { status?: string }): boolean =>
  issue.status === "Open" || issue.status === NEEDS_FOLLOWUP;

/** "Open" is every issue still running, those marked to follow up included. */
export type StatusFilter = "all" | "Open" | "Closed" | typeof NEEDS_FOLLOWUP;

export interface IssueFilter {
  nodeId: string | null;
  /** A UTC day: only the issues that were running on it. */
  day: string | null;
  status: StatusFilter;
  /** Lower-cased, or null for every severity. */
  severity: string | null;
}

/** Whether the issue was running on `day`: from the day it occurred to the
 *  day it was closed. One still open is running yet, so it covers every day
 *  since; the day it was last seen only ends one that is no longer open and
 *  has no closing date. */
export function covers(issue: FleetIssue, day: string): boolean {
  if (!issue.occurred || issue.occurred > day) return false;
  const end = issue.closed_on ?? (isOpen(issue) ? undefined : issue.last_seen);
  return !end || day <= end;
}

const rank = (severity: string | undefined): number => {
  const at = SEVERITIES.findIndex((s) => s === severity);
  return at < 0 ? SEVERITIES.length : at;
};

/** The issues the filter lets through. For one day, the worst first, since the
 *  question is why the day reads as it does; otherwise the newest first. */
export function filterIssues(issues: readonly FleetIssue[], filter: IssueFilter): FleetIssue[] {
  const kept = issues.filter(
    (issue) =>
      (!filter.nodeId || issue.node_id === filter.nodeId) &&
      (!filter.day || covers(issue, filter.day)) &&
      (filter.status === "all" ||
        (filter.status === "Open" ? isOpen(issue) : issue.status === filter.status)) &&
      (!filter.severity || issue.severity?.toLowerCase() === filter.severity),
  );
  const newest = (a: FleetIssue, b: FleetIssue) =>
    (b.created ?? "").localeCompare(a.created ?? "") || (b.occurred ?? "").localeCompare(a.occurred ?? "");
  return kept.sort((a, b) =>
    filter.day
      ? rank(a.severity) - rank(b.severity) || newest(a, b)
      : newest(a, b) || rank(a.severity) - rank(b.severity),
  );
}

/** How a day reads on the uptime grid once the issues are taken into account,
 *  given how it was recorded: up, up with an issue, or down.
 *
 *  Only issues of Low or above colour a day up; an Info one does not, marked
 *  known or not. A day up takes the severity of the worst issue running that
 *  is not marked known, and is grey, a known reason, once every one of Low or
 *  above running is known. A day down is grey where an issue marked known was
 *  running on it and none of Low or above was left unmarked: marking is what
 *  accounts for the node being off, whatever the marked issue is called or
 *  rated, an Info one included. Otherwise it stays down. A day recorded with
 *  an issue that no issue here covers reads as medium, the least the record
 *  meant by it. */
export function dayState(
  issues: readonly FleetIssue[],
  nodeId: string,
  day: string,
  recorded: "ok" | "issue" | "down",
): "ok" | "low" | "medium" | "high" | "down" | "expected" {
  const running = issues.filter((issue) => issue.node_id === nodeId && covers(issue, day));
  const counted = running.filter((issue) => issue.severity !== undefined && issue.severity !== "Info");
  const open = counted.filter((issue) => !issue.known);
  if (recorded === "down") return !open.length && running.some((issue) => issue.known) ? "expected" : "down";
  if (!counted.length) return recorded === "issue" ? "medium" : "ok";
  if (!open.length) return "expected";
  const worst = Math.min(...open.map((issue) => rank(issue.severity)));
  return worst === 0 ? "high" : worst === 1 ? "medium" : "low";
}

/** The columns the list can be put in order by. */
export type SortKey =
  | "occurred"
  | "node"
  | "type"
  | "severity"
  | "status"
  | "known"
  | "issue"
  | "closed_on"
  | "last_seen"
  | "created";

export interface Sort {
  key: SortKey;
  dir: "asc" | "desc";
}

/** `issues` in order of one column, keeping the order they came in among
 *  equals. Severity runs High to Info ascending; an empty value is last
 *  either way. `named` gives a node's owner-or-name and its type. */
export function sortIssues(
  issues: readonly FleetIssue[],
  sort: Sort,
  named: (nodeId: string) => { label: string; type: string | null },
): FleetIssue[] {
  const value = (issue: FleetIssue): string | number | null => {
    switch (sort.key) {
      case "node":
        return named(issue.node_id).label.toLowerCase();
      case "type":
        return named(issue.node_id).type?.toLowerCase() ?? null;
      case "severity":
        return issue.severity ? rank(issue.severity) : null;
      case "known":
        return issue.known ? 0 : 1;
      case "issue":
        return issue.issue.toLowerCase();
      default:
        return issue[sort.key] ?? null;
    }
  };
  const way = sort.dir === "asc" ? 1 : -1;
  return issues
    .map((issue, at) => ({ issue, at, v: value(issue) }))
    .sort((a, b) => {
      if (a.v === null || b.v === null) return a.v === b.v ? a.at - b.at : a.v === null ? 1 : -1;
      const order =
        typeof a.v === "number" && typeof b.v === "number" ? a.v - b.v : String(a.v).localeCompare(String(b.v));
      return order * way || a.at - b.at;
    })
    .map((entry) => entry.issue);
}

/** The figure of the fleet's history that best shows an issue, for drawing it
 *  against time: whether the node was reachable, what its tracker made, how
 *  much of its radio's data it processed, how its deployments went, how long it
 *  has sat on its software. */
export function figureFor(issue: string): string {
  const name = issue.replace(/^Acknowledged: /, "");
  if (/^Tracker:/.test(name)) return "tracks_4h";
  if (/^Radio:/.test(name)) return "radioShare24h";
  if (/deployment/i.test(name)) return "failed_deployments";
  if (/version differs|changed since|rollout|Dev build/i.test(name)) return "days_on_os";
  if (/Offline|overdue|tunnel|not receiving/i.test(name)) return "pct_online";
  return "issues";
}

/** Where an issue's graph is: the Fleet Visualization explorer, on that figure
 *  over time for that node. Null for an issue that is the whole fleet's. */
export function graphLink(issue: FleetIssue): string | null {
  if (!/^[A-Za-z0-9][A-Za-z0-9_-]*$/.test(issue.node_id)) return null;
  return `/fleet-visualization?view=explorer&y=${figureFor(issue.issue)}&node=${encodeURIComponent(issue.node_id)}`;
}
