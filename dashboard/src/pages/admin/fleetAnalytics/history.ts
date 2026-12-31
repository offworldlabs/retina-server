/**
 * The fleet day by day, as /api/admin/fleet-history records it, and what the
 * Fleet Visualization page draws from it: the uptime grid, a figure over time,
 * and one figure against another across the fleet as it stands now.
 */

import type { FleetDataRow } from "../fleetData/fleetData";

/** What a node was on a day: working, working with a Medium or High issue
 *  open, offline, or offline for a reason that was followed up and expected. */
/** How a node stood on a day. "unknown" is never recorded: it is a day the
 *  node was in service that nothing is known of. Nor are "low", "medium" and
 *  "high": a day up with an issue open, by the worst one that is not known. */
export type DayState = "ok" | "issue" | "low" | "medium" | "high" | "down" | "expected" | "unknown";

/** One node on one day. `state` and the figures are each there only where
 *  they were known. */
export interface HistoryRecord {
  state?: DayState;
  [figure: string]: string | number | undefined;
}

export interface FleetHistory {
  /** The fleet-wide releases, to mark on the days they went out. */
  releases: { date: string; label: string }[];
  /** Oldest first. `date` is YYYY-MM-DD; `recorded_at` is when the day was
   *  last written, where the server recorded it. */
  days: { date: string; nodes: Record<string, HistoryRecord>; recorded_at?: string }[];
  /** The day each node was first brought up, where that is known from before
   *  the server first heard from it. */
  first_online?: Record<string, string>;
}

/** A figure the history holds for a node on a day, to draw against time. */
export interface HistoryFigure {
  key: string;
  label: string;
}

export const HISTORY_FIGURES: readonly HistoryFigure[] = [
  { key: "tracks_4h", label: "Tracks (4 h)" },
  { key: "detections_4h", label: "Detections (4 h)" },
  { key: "furthest_track_km", label: "Furthest Track (km)" },
  { key: "detection_area_sq_mi", label: "Est. Detection Area (mi²)" },
  { key: "pct_online", label: "% Online Since Tracker Start" },
  { key: "days_without_issue", label: "Days Without Med/High Issue" },
  { key: "issues", label: "Open Issues" },
  { key: "days_on_os", label: "Days on OS" },
  { key: "deployments", label: "Deployments" },
  { key: "failed_deployments", label: "Failed Deployments" },
  // From the daily record: what each running total grew by that day, and the
  // open issues at each severity.
  { key: "tracks_day", label: "Tracks (that day)" },
  { key: "detections_day", label: "Detections (that day)" },
  { key: "errors_day", label: "Errors (that day)" },
  { key: "issues_high", label: "Open Issues, High" },
  { key: "issues_medium", label: "Open Issues, Medium" },
  { key: "issues_low", label: "Open Issues, Low" },
  { key: "issues_info", label: "Open Issues, Info" },
];

/** A figure the Fleet Data rows hold now, to draw one against another. */
export interface LiveFigure {
  key: string;
  label: string;
  value: (row: FleetDataRow) => number | null;
}

const share = (value: number | null): number | null => (value === null ? null : Math.floor(value * 1000) / 10);

export const LIVE_FIGURES: readonly LiveFigure[] = [
  { key: "availability24h", label: "% Online (24 h)", value: (r) => share(r.availability24h) },
  { key: "availability7d", label: "% Online (7 d)", value: (r) => share(r.availability7d) },
  { key: "radioShare24h", label: "Radio data processed (%)", value: (r) => share(r.radioShare24h) },
  { key: "daysSinceFirstOnline", label: "Days Since First Online", value: (r) => r.daysSinceFirstOnline },
  { key: "tracksPerDay", label: "Tracks / Day (avg)", value: (r) => r.tracksPerDay },
  { key: "detectionsPerDay", label: "Detections / Day (avg)", value: (r) => r.detectionsPerDay },
  { key: "tracks", label: "Tracks (all time)", value: (r) => r.tracks },
  { key: "detections", label: "Detections (all time)", value: (r) => r.detections },
  { key: "areaSqMi", label: "Coverage Seen (all time, mi²)", value: (r) => r.areaSqMi },
  { key: "avgSnr", label: "Avg SNR (dB)", value: (r) => r.avgSnr },
  { key: "rank", label: "Rank", value: (r) => r.rank },
  { key: "errors24h", label: "Errors (24 h)", value: (r) => r.errors24h },
  { key: "frequencyMHz", label: "MHz", value: (r) => (r.frequencyHz === null ? null : r.frequencyHz / 1e6) },
  { key: "cpuPct", label: "CPU %", value: (r) => r.cpuPct },
  { key: "tempC", label: "Temp (°C)", value: (r) => r.tempC },
  { key: "diskFreeGb", label: "Disk Free (GB)", value: (r) => (r.diskFreeMb === null ? null : r.diskFreeMb / 1024) },
  { key: "ramGb", label: "RAM (GB)", value: (r) => r.ramGb },
  { key: "powerW", label: "Est. Power (W)", value: (r) => r.powerW },
  { key: "latitude", label: "Latitude", value: (r) => r.latitude },
  { key: "longitude", label: "Longitude", value: (r) => r.longitude },
  { key: "altitudeFt", label: "Altitude (ft)", value: (r) => r.altitudeFt },
];

/** Any figure the page can draw, on either axis. One with `value` is read off
 *  the Fleet Data rows as they stand; one without is known only from the
 *  recorded days. Either is looked up in the history under its key, so a
 *  figure draws against time from the day it starts being recorded. */
export interface Figure {
  key: string;
  label: string;
  value?: (row: FleetDataRow) => number | null;
}

export const FIGURES: readonly Figure[] = [...LIVE_FIGURES, ...HISTORY_FIGURES];

/** Each node's most recent recorded value of `figure`. */
export function latest(history: FleetHistory | null, figure: string): Map<string, number> {
  const found = new Map<string, number>();
  for (const day of history?.days ?? []) {
    for (const [nodeId, record] of Object.entries(day.nodes)) {
      const value = record[figure];
      if (typeof value === "number" && Number.isFinite(value)) found.set(nodeId, value);
    }
  }
  return found;
}

/** When a node was first brought up, in epoch seconds: the earlier of the day
 *  on record for it and the moment the server first heard from it. Null with
 *  neither. */
export function broughtOnline(row: FleetDataRow, history: FleetHistory | null): number | null {
  const recorded = row.nodeId ? history?.first_online?.[row.nodeId] : undefined;
  const day = recorded ? Date.parse(`${recorded.slice(0, 10)}T00:00:00Z`) / 1000 : NaN;
  const known = [day, row.firstOnline].filter((t): t is number => typeof t === "number" && Number.isFinite(t));
  return known.length ? Math.min(...known) : null;
}

/** `rows` with the node longest in service first, and one of no known start
 *  last. Nodes of the same start keep the order they came in. */
export function byBroughtOnline(rows: readonly FleetDataRow[], history: FleetHistory | null): FleetDataRow[] {
  const started = new Map(rows.map((r) => [r, broughtOnline(r, history)]));
  return [...rows].sort((a, b) => {
    const [ta, tb] = [started.get(a) ?? null, started.get(b) ?? null];
    if (ta === null || tb === null) return ta === tb ? 0 : ta === null ? 1 : -1;
    return ta - tb;
  });
}

/** What a node is called on a chart: its system's name, else its owner, else
 *  its id. */
export function nodeLabel(row: Pick<FleetDataRow, "nodeId" | "systemName" | "owner">): string {
  return row.systemName ?? row.owner ?? row.nodeId ?? "";
}

export interface UptimeRow {
  nodeId: string;
  /** One per date of the grid; null where nothing is known. */
  cells: (DayState | null)[];
  /** Which cells were not recorded but worked out: the node has not been
   *  heard from since before that day, so it was offline. */
  inferred: boolean[];
  /** Which cells were not recorded but are up because the server itself
   *  heard from the node that day: the day it was first or last seen. */
  seen: boolean[];
  /** The share of its days the node was up, 0 to 100, or null with none to
   *  count. A day it was expected to be offline is left out of the count: it
   *  is neither up nor an outage. */
  up: number | null;
}

export interface UptimeGrid {
  dates: string[];
  rows: UptimeRow[];
  /** The release, if any, on each date. */
  releases: (string | null)[];
}

/** What the server knows of a node that fills a day nothing was recorded
 *  for: when it was last heard from, in epoch seconds, and whether it was
 *  taken out of service on purpose. */
export interface LastHeard {
  lastSeen: number | null;
  /** When the server first heard from it, in epoch seconds. */
  firstSeen?: number | null;
  /** When it was brought online, in epoch seconds: the start of its service. */
  online?: number | null;
  retired: boolean;
}

/** The last `window` days of the history as a grid, a row for each of
 *  `nodeIds` in that order. A window of 0 is every day there is.
 *
 *  A day with nothing recorded for a node is offline where `heard` says the
 *  node had already gone quiet by then: the whole of that day falls after it
 *  was last heard from. It is expected-offline if that is how the node's
 *  last recorded day stood, and down otherwise. A retired node is left blank, being out of service and
 *  not in trouble, and so is a day before a node went quiet, which could have
 *  been anything.
 *
 *  A day nothing was recorded for is up where the server heard from the node
 *  on it: the day it was first seen and the day it was last seen. So a node
 *  the server knows always has a day marked, recorded or not.
 *
 *  Any other day from the one the node was brought online is unknown: it was
 *  in service and nothing says how it stood. A day before that is blank, and
 *  so is a retired node's after it was last heard from. Neither an unknown
 *  day nor an expected one counts towards the share of days up.
 *
 *  A day recorded as up, up with an issue, or down is what `adjust` makes of
 *  it: the page passes the issues' reading (fleetIssues, dayState). */
/** `days` with every calendar day between its first and its last: a day
 *  nothing was recorded on comes back with no nodes, so the grid has a column
 *  for it and each node's cell is worked out as for any unrecorded day. */
export function everyDay(days: FleetHistory["days"]): FleetHistory["days"] {
  const filled: FleetHistory["days"] = [];
  for (const day of days) {
    const before = filled[filled.length - 1];
    if (before) {
      const end = Date.parse(`${day.date}T00:00:00Z`);
      let at = Date.parse(`${before.date}T00:00:00Z`) + 86_400_000;
      // Bounded, in case a date on file is not one.
      for (let n = 0; at < end && n < 3660; n++, at += 86_400_000) {
        filled.push({ date: new Date(at).toISOString().slice(0, 10), nodes: {} });
      }
    }
    filled.push(day);
  }
  return filled;
}

export function uptimeGrid(
  history: FleetHistory,
  nodeIds: readonly string[],
  window: number,
  heard: ReadonlyMap<string, LastHeard> = new Map(),
  adjust: (nodeId: string, date: string, recorded: "ok" | "issue" | "down") => DayState = (_n, _d, recorded) =>
    recorded,
): UptimeGrid {
  const all = everyDay(history.days);
  const days = window > 0 ? all.slice(-window) : all;
  const released = new Map(history.releases.map((r) => [r.date, r.label]));
  const starts = days.map((d) => Date.parse(`${d.date}T00:00:00Z`) / 1000);
  return {
    dates: days.map((d) => d.date),
    releases: days.map((d) => released.get(d.date) ?? null),
    rows: nodeIds.map((nodeId) => {
      const last = heard.get(nodeId);
      const inferred = days.map(
        (d, i) =>
          !d.nodes[nodeId]?.state && !!last && !last.retired && last.lastSeen !== null && last.lastSeen < starts[i]!,
      );
      // How the node stood on the last day anything was recorded for it.
      let lastState: DayState | undefined;
      for (const d of history.days) lastState = d.nodes[nodeId]?.state ?? lastState;
      const quiet: DayState = lastState === "expected" ? "expected" : "down";
      const heardOn = (at: number | null | undefined, i: number) =>
        typeof at === "number" && at >= starts[i]! && at < starts[i]! + 86400;
      const seen = days.map(
        (d, i) => !d.nodes[nodeId]?.state && (heardOn(last?.firstSeen, i) || heardOn(last?.lastSeen, i)),
      );
      const online = last?.online;
      const inService = (i: number) =>
        typeof online === "number" &&
        online < starts[i]! + 86400 &&
        !(last?.retired && typeof last.lastSeen === "number" && last.lastSeen < starts[i]!);
      // A day up or down is read again against the issues that ran on it.
      const read = (state: DayState | null, date: string): DayState | null =>
        state === "ok" || state === "issue" || state === "down" ? adjust(nodeId, date, state) : state;
      const cells = days.map((d, i): DayState | null =>
        read(
          d.nodes[nodeId]?.state ?? (seen[i] ? "ok" : inferred[i] ? quiet : inService(i) ? "unknown" : null),
          d.date,
        ),
      );
      const known = cells.filter((c) => c !== null && c !== "expected" && c !== "unknown");
      const up = known.filter((c) => c !== "down").length;
      return { nodeId, cells, inferred, seen, up: known.length ? Math.round((up / known.length) * 1000) / 10 : null };
    }),
  };
}

/** One point in time of a line chart: the date, and each node's value under
 *  its id where it had one. */
export type TimePoint = { date: string; [nodeId: string]: number | string };

/** `figure` over time for `nodeIds`: a point for each day at least one of
 *  them had a value, oldest first. With `average`, one series under the key
 *  "average" in place of one a node. */
export function timeSeries(
  history: FleetHistory,
  figure: string,
  nodeIds: readonly string[],
  average = false,
): TimePoint[] {
  const points: TimePoint[] = [];
  for (const day of history.days) {
    const point: TimePoint = { date: day.date };
    const values: number[] = [];
    for (const nodeId of nodeIds) {
      const value = day.nodes[nodeId]?.[figure];
      if (typeof value !== "number" || !Number.isFinite(value)) continue;
      values.push(value);
      if (!average) point[nodeId] = value;
    }
    if (!values.length) continue;
    if (average) point.average = Math.round((values.reduce((sum, v) => sum + v, 0) / values.length) * 10) / 10;
    points.push(point);
  }
  return points;
}

export interface ScatterPoint {
  nodeId: string;
  label: string;
  x: number;
  y: number;
}

/** One figure against another across `rows`, a point for each node that has
 *  both: read off the row where the figure is one of the row's, else the last
 *  value recorded for the node. */
export function scatter(
  rows: readonly FleetDataRow[],
  x: Figure,
  y: Figure,
  history: FleetHistory | null = null,
): ScatterPoint[] {
  const read = (figure: Figure) => {
    const recorded = figure.value ? null : latest(history, figure.key);
    return (row: FleetDataRow): number | null =>
      figure.value ? figure.value(row) : ((row.nodeId ? recorded!.get(row.nodeId) : undefined) ?? null);
  };
  const [readX, readY] = [read(x), read(y)];
  const points: ScatterPoint[] = [];
  for (const row of rows) {
    const px = readX(row);
    const py = readY(row);
    if (row.nodeId && px !== null && py !== null) {
      points.push({ nodeId: row.nodeId, label: nodeLabel(row), x: px, y: py });
    }
  }
  return points;
}
