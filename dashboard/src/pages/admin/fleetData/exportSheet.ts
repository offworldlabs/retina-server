/**
 * The Fleet Data rows as a sheet to download: the fleet check-in workbook's
 * Fleet Status layout, one column a field, owner and system name apart, and
 * every value as a number or a date Excel can sort on.
 */

import { ERRORS_HELD, type FleetDataRow } from "./fleetData";
import type { Cell, Sheet } from "./xlsx";

/** A moment in epoch seconds as "2026-12-07 15:31", in UTC. */
const utc = (at: number | null): string | null =>
  at === null
    ? null
    : new Date(at * 1000).toISOString().slice(0, 16).replace("T", " ");

/** A moment in epoch seconds as a date cell. */
const moment = (at: number | null): Date | null => (at === null ? null : new Date(at * 1000));

const round = (value: number | null, places: number): number | null =>
  value === null ? null : Math.round(value * 10 ** places) / 10 ** places;

/** A share from 0 to 1 as a percentage to one place. */
const percent = (share: number | null): number | null =>
  share === null ? null : Math.floor(share * 1000) / 10;

/** What the file covers: today, or the last seven days. The span only
 *  reaches the errors, the one thing here the server holds a week of; every
 *  other column is the node as it stands now. */
export type ExportDays = 1 | 7;

type ExportColumn = [
  group: string,
  header: string | ((days: ExportDays) => string),
  value: (row: FleetDataRow, days: ExportDays, now: number) => Cell,
];

/** Where a value came from, as the sheet names it. */
const FROM: Record<string, string> = {
  mender: "Mender",
  node: "Node",
  "node-stale": "Node (Mender out of date)",
  stale: "Mender (out of date)",
};

const span = (days: ExportDays) => (days === 1 ? "24 h" : "7 d");

/** The node's errors inside the span, oldest first. */
const errorsIn = (row: FleetDataRow, days: ExportDays, now: number) =>
  days === 1 ? row.errors : row.errorsHeld.filter((e) => Date.parse(e.at) / 1000 >= now - days * 86400);

const COLUMNS: readonly ExportColumn[] = [
  ["System", "Node ID", (r) => r.nodeId],
  ["System", "Owner", (r) => r.owner],
  ["System", "System Name", (r) => r.systemName],
  ["System", "Server ID", (r) => r.nodeRef],
  ["System", "Contact Email/Discord", (r) => r.contact],
  ["System", "Type", (r) => r.type],
  ["System", "Account", (r) => r.account],
  ["System", "Note", (r) => r.note],
  ["Connectivity", "Mender Status", (r) => r.menderStatus],
  ["Connectivity", "Server Status", (r) => r.serverStatus],
  ["Connectivity", "Node State", (r) => r.state],
  ["Connectivity", "First Online (UTC)", (r) => moment(r.firstOnline)],
  ["Connectivity", "Days Since First Online", (r) => r.daysSinceFirstOnline],
  ["Connectivity", "Last Seen (UTC)", (r) => moment(r.lastSeen)],
  ["Connectivity", "% Online (24 h)", (r) => percent(r.availability24h)],
  ["Connectivity", "% Online (7 d)", (r) => percent(r.availability7d)],
  ["Connectivity", "Radio data processed (%)", (r) => percent(r.radioShare24h)],
  ["Connectivity", "Up Since Boot (h)", (r) => (r.uptimeS === null ? null : round(r.uptimeS / 3600, 1))],
  [
    "Issues",
    (days) => `Errors (${span(days)})`,
    // A count the server could not hold all of is written as a least: "64+".
    (r, days) => {
      const [count, floor] = days === 1 ? [r.errors24h, r.errorsFloor] : [r.errorsWeek, r.errorsWeekFloor];
      return count !== null && floor ? `${count}+` : count;
    },
  ],
  // The newest error in the sheet's own span, as the count and the list are.
  ["Issues", "Latest Error", (r, days, now) => errorsIn(r, days, now).slice(-1)[0]?.message ?? null],
  // Every error behind the count, newest first, a line each with its time.
  // Excel holds 32,767 characters in a cell; a list past that is cut short.
  [
    "Issues",
    (days) => `Latest Errors (${span(days)}, up to ${ERRORS_HELD})`,
    (r, days, now) => {
      const errors = errorsIn(r, days, now);
      return errors.length
        ? [...errors]
            .reverse()
            .map((e) => `${e.at.slice(0, 19).replace("T", " ")} UTC  ${e.message}`)
            .join("\n")
            .slice(0, 32000)
        : null;
    },
  ],
  ["Issues", "Open Issues", (r) => (r.openIssues ? Object.values(r.openIssues).reduce((sum, n) => sum + n, 0) : null)],
  ["Issues", "Highest Severity", (r) => r.worstSeverity],
  ["Node Settings", "MHz", (r) => (r.frequencyHz === null ? null : round(r.frequencyHz / 1e6, 1))],
  ["Node Settings", "Station", (r) => r.station],
  ["Node Settings", "CPU %", (r) => round(r.cpuPct, 0)],
  ["Node Settings", "Temp (°C)", (r) => round(r.tempC, 0)],
  ["Node Settings", "Disk Free (GB)", (r) => (r.diskFreeMb === null ? null : round(r.diskFreeMb / 1024, 1))],
  ["Node Settings", "Connection", (r) => r.connection],
  ["Node Settings", "RAM (GB)", (r) => r.ramGb],
  ["Node Settings", "Est. Power (W)", (r) => r.powerW],
  ["Tracker", "Tracks / Day (avg)", (r) => round(r.tracksPerDay, 0)],
  ["Tracker", "Detections / Day (avg)", (r) => round(r.detectionsPerDay, 0)],
  ["Tracker", "Tracks (all time)", (r) => r.tracks],
  ["Tracker", "Detections (all time)", (r) => r.detections],
  ["Tracker", "Coverage Seen (all time, mi²)", (r) => round(r.areaSqMi, 0)],
  ["Tracker", "Avg SNR (dB)", (r) => round(r.avgSnr, 1)],
  ["Tracker", "Rank", (r) => r.rank],
  ["Software", "OS Version", (r) => r.osVersion],
  ["Software", "OS Version From", (r) => FROM[r.osSource ?? ""] ?? null],
  ["Software", "OS Version, Other Source Says", (r) => r.osOtherSays],
  ["Software", "retina-node Version", (r) => r.retinaNode],
  ["Software", "retina-node Version From", (r) => FROM[r.retinaNodeSource ?? ""] ?? null],
  ["Software", "retina-node Version, Other Source Says", (r) => r.retinaNodeOtherSays],
  ["Software", "Last Update", (r) => r.lastUpdate],
  ["Software", "Last Update Result", (r) => r.lastUpdateStatus],
  ["Software", "Last Update (UTC)", (r) => moment(r.lastUpdateAt)],
  ["Software", "Failed Updates", (r) => r.failedUpdates],
  ["Software", "Last Failed Update", (r) => r.lastFailure],
  ["Software", "Last Failed Update (UTC)", (r) => moment(r.lastFailureAt)],
  ["Software", "Mender Check-in (UTC)", (r) => moment(r.menderCheckin)],
  ["Software", "Update Poll (s)", (r) => r.updatePollS],
  ["Software", "Inventory Poll (s)", (r) => r.inventoryPollS],
  ["Software", "OS Updated (UTC)", (r) => moment(r.osUpdated)],
  ["Software", "Inventory Updated (UTC)", (r) => moment(r.inventoryUpdated)],
  ["Software", "Device", (r) => r.device],
  ["Software", "Device Type", (r) => r.deviceType],
  ["Software", "blah2 Version", (r) => r.blah2],
  ["Software", "Tracker Version", (r) => r.tracker],
  ["Software", "Config Version", (r) => r.configVersion],
  ["Location", "Latitude", (r) => r.latitude],
  ["Location", "Longitude", (r) => r.longitude],
  ["Location", "Altitude (ft)", (r) => round(r.altitudeFt, 0)],
  ["Location", "Country", (r) => r.country],
  ["Location", "State", (r) => r.region],
  ["Location", "City", (r) => r.city],
];

/** The sheet for `rows`, in the order given, as they stood at `takenAt`. */
export function fleetSheet(rows: readonly FleetDataRow[], takenAt: Date, days: ExportDays = 1): Sheet {
  const now = takenAt.getTime() / 1000;
  const groups: Sheet["groups"] = [];
  for (const [group] of COLUMNS) {
    const last = groups[groups.length - 1];
    if (last?.name === group) last.span += 1;
    else groups.push({ name: group, span: 1 });
  }
  return {
    name: "Fleet Data",
    title:
      `Offworld fleet data, snapshot taken ${utc(now)} UTC, ${rows.length} node${rows.length === 1 ? "" : "s"}` +
      (days === 7 ? ", errors over the last 7 days" : ""),
    groups,
    headers: COLUMNS.map(([, header]) => (typeof header === "string" ? header : header(days))),
    rows: rows.map((row) => COLUMNS.map(([, , value]) => value(row, days, now))),
    frozenColumns: 3,
  };
}

/** The file's name: fleet_data_2026-12-07_1531.xlsx, in UTC, with _7d before
 *  the extension for the seven-day one. */
export function fleetFileName(takenAt: Date, days: ExportDays = 1): string {
  const stamp = takenAt.toISOString();
  return `fleet_data_${stamp.slice(0, 10)}_${stamp.slice(11, 13)}${stamp.slice(14, 16)}${days === 7 ? "_7d" : ""}.xlsx`;
}
