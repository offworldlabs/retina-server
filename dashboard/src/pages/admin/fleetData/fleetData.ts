/**
 * The Fleet Data page's rows: one per node, joined in the browser from the
 * admin reads the console already has. Nothing here writes, and nothing here
 * needs a route of its own on the server.
 *
 * The fleet read (/api/admin/fleet) decides which nodes there are. The rest
 * hang off it: the heartbeat reports and the performance rows by node_id, the
 * node list and the analytics by node_ref.
 */

import type {
  AdminFleet,
  AdminFleetRow,
  AdminPerformanceRow,
} from "../../../types";
import { SEVERITIES, type FleetIssue } from "../fleetIssues/issues";

/** A node's last heartbeat as /api/admin/node-reports lists it. */
export interface NodeReportRow {
  node_id: string;
  node_ref?: string | null;
  received_at?: string | null;
  state?: string | null;
  state_since?: string | null;
  uptime_s?: number | null;
  config_version?: number | null;
  health?: {
    cpu_pct?: number | null;
    disk_free_mb?: number | null;
    temp_c?: number | null;
    blah2?: string | null;
    adsb?: string | null;
  } | null;
  versions?: {
    owl_os?: string | null;
    retina_node?: string | null;
    blah2_image?: string | null;
    retina_tracker?: string | null;
  } | null;
  errors?: { at: string; message: string }[] | null;
}

/** One node of /api/radar/nodes, which keys them by node_ref. */
export interface RadarNode {
  status?: string | null;
  name?: string | null;
  last_heartbeat?: string | null;
  frequency?: number | null;
  location?: {
    rx_lat?: number | null;
    rx_lon?: number | null;
    rx_alt_ft?: number | null;
  } | null;
}

/** One node of /api/radar/analytics, keyed by node_ref as well. */
export interface NodeAnalytics {
  metrics?: {
    availability_24h?: number | null;
    availability_7d?: number | null;
    total_detections?: number | null;
    total_tracks?: number | null;
    avg_snr?: number | null;
  } | null;
  /** The polygon is [lat, lon] pairs. */
  empirical_coverage?: { polygon?: [number, number][] | null } | null;
}

/** What an operator wrote down about one node, from /api/admin/fleet-data.
 *  A field never set is absent. */
export interface NodeNotes {
  system_name?: string;
  owner?: string;
  contact?: string;
  type?: string;
  note?: string;
  connection?: string;
  ram_gb?: string;
  est_power_w?: string;
  country?: string;
  state?: string;
  city?: string;
  /** Epoch seconds. */
  updated_at?: number;
  updated_by?: string | null;
}

/** /api/admin/fleet-data: the notes by node_id, and the types a node may be. */
export interface FleetNotes {
  nodes: Record<string, NodeNotes>;
  types: string[];
}

/** The fields an operator edits, as the edit form holds and sends them. */
export type NotesPatch = Record<(typeof NOTE_FIELDS)[number], string>;

/** Every field an operator keeps, in the order the edit form shows them. */
export const NOTE_FIELDS = [
  "system_name",
  "owner",
  "contact",
  "type",
  "note",
  "connection",
  "ram_gb",
  "est_power_w",
  "country",
  "state",
  "city",
] as const;

/** Everything the page fetched. Only the fleet read is required; a source
 *  that failed is null and named in `failed`. */
export interface FleetDataSources {
  fleet: AdminFleet;
  reports: NodeReportRow[] | null;
  nodes: Record<string, RadarNode> | null;
  analytics: Record<string, NodeAnalytics> | null;
  performance: AdminPerformanceRow[] | null;
  notes: FleetNotes | null;
  /** The fleet's issues, where the page asked for them and they loaded. */
  issues?: FleetIssue[] | null;
  /** The daily record's days, oldest first, where the page asked for them. */
  days?: { date: string; nodes: Record<string, Record<string, unknown>> }[] | null;
  failed: string[];
}

/** How many open issues a node has at each severity. */
export type IssueCounts = Record<(typeof SEVERITIES)[number], number>;

export type ServerStatus =
  "Online" | "Offline" | "Retired" | "Blocked" | "Not registered";

/** One node as the page shows it. Null is "not known", never zero. */
export interface FleetDataRow {
  key: string;
  nodeId: string | null;
  nodeRef: string | null;
  /** The four an operator keeps, null until one is written. */
  systemName: string | null;
  owner: string | null;
  contact: string | null;
  type: string | null;
  note: string | null;
  /** The address of the account that claimed the node, else its contact's. */
  account: string | null;
  /** Kept by hand as well: what the node is, and where it sits. */
  connection: string | null;
  ramGb: number | null;
  powerW: number | null;
  country: string | null;
  region: string | null;
  city: string | null;
  /** The running totals over the days since the node first came online. */
  tracksPerDay: number | null;
  detectionsPerDay: number | null;
  serverStatus: ServerStatus;
  /** Out of service: given the type "Retired" by hand, or retired on the
   *  server. Left out of the counts, and of every list unless asked for. */
  retired: boolean;
  menderStatus: string | null;
  firstOnline: number | null;
  daysSinceFirstOnline: number | null;
  lastSeen: number | null;
  availability24h: number | null;
  availability7d: number | null;
  state: string | null;
  uptimeS: number | null;
  tracks: number | null;
  detections: number | null;
  areaSqMi: number | null;
  avgSnr: number | null;
  rank: number | null;
  errors24h: number | null;
  /** Whether that count is a least: the server holds each node's last
   *  ERRORS_HELD errors only, and all of them are inside the 24 hours. */
  errorsFloor: boolean;
  /** Errors over the last 7 days: the daily record's counts added up, or what
   *  the last report holds where that is more. A least where `errorsWeekFloor`. */
  errorsWeek: number | null;
  errorsWeekFloor: boolean;
  /** The node's open issues by severity; null where the issues were not read. */
  openIssues: IssueCounts | null;
  /** The worst severity among them; null with none open. */
  worstSeverity: (typeof SEVERITIES)[number] | null;
  lastError: string | null;
  /** The errors behind that count, oldest first, each with when it was. */
  errors: { at: string; message: string }[];
  osVersion: string | null;
  /** When Mender last had the node's inventory: what it reports of itself. */
  inventoryUpdated: number | null;
  /** When the node's OS was last changed. Not known to the server yet. */
  osUpdated: number | null;
  /** The artifact Mender last saw installed, and the kind of device it is. */
  device: string | null;
  deviceType: string | null;
  /** Every error the node's last report holds, oldest first: further back
   *  than the 24 hours `errors` keeps. */
  errorsHeld: { at: string; message: string }[];
  blah2: string | null;
  tracker: string | null;
  configVersion: number | null;
  frequencyHz: number | null;
  station: string | null;
  cpuPct: number | null;
  tempC: number | null;
  diskFreeMb: number | null;
  latitude: number | null;
  longitude: number | null;
  altitudeFt: number | null;
}

const DAY_S = 86_400;
/** A node heard from within this long is online when the node list, which
 *  says so outright, could not be read. */
const ONLINE_WITHIN_S = 300;
const EARTH_RADIUS_KM = 6371.0088;
const SQ_KM_PER_SQ_MI = 2.589988;

/** The area a [lat, lon] polygon encloses, in square miles, or null for
 *  fewer than three corners. The corners are projected onto a plane about
 *  their middle latitude, which is within a fraction of a percent for a
 *  polygon the size of a node's coverage. */
export function polygonAreaSqMi(
  polygon: readonly (readonly [number, number])[] | null | undefined,
): number | null {
  if (!polygon || polygon.length < 3) return null;
  const toRad = Math.PI / 180;
  const midLat = polygon.reduce((sum, [lat]) => sum + lat, 0) / polygon.length;
  const scaleX = EARTH_RADIUS_KM * Math.cos(midLat * toRad) * toRad;
  const scaleY = EARTH_RADIUS_KM * toRad;
  let twice = 0;
  for (let i = 0; i < polygon.length; i++) {
    const [lat1, lon1] = polygon[i]!;
    const [lat2, lon2] = polygon[(i + 1) % polygon.length]!;
    twice += lon1 * scaleX * (lat2 * scaleY) - lon2 * scaleX * (lat1 * scaleY);
  }
  const sqKm = Math.abs(twice) / 2;
  return Number.isFinite(sqKm) ? sqKm / SQ_KM_PER_SQ_MI : null;
}

function serverStatus(
  row: AdminFleetRow,
  node: RadarNode | undefined,
  nodesRead: boolean,
  now: number,
): ServerStatus {
  if (row.presence === "mender_only") return "Not registered";
  if (row.status === "retired") return "Retired";
  if (row.status === "blocked") return "Blocked";
  if (node?.status) return node.status === "active" ? "Online" : "Offline";
  if (nodesRead) return "Offline";
  return row.last_seen_at !== null && now - row.last_seen_at <= ONLINE_WITHIN_S
    ? "Online"
    : "Offline";
}

/** An empty string from a heartbeat is a version the node did not report. */
const text = (value: string | null | undefined): string | null =>
  value ? value : null;
const num = (value: number | null | undefined): number | null =>
  typeof value === "number" && Number.isFinite(value) ? value : null;

/** A number an operator typed, or null for none or for text that is not one. */
const amount = (value: string | null | undefined): number | null => {
  const n = value ? Number(value) : NaN;
  return Number.isFinite(n) ? n : null;
};

/** A running total as an average a day since the node first came online. The
 *  span is never under a day, so a node a few hours old is not flattered. */
function perDay(total: number | null, firstSeen: number | null, now: number): number | null {
  if (total === null || firstSeen === null) return null;
  return total / Math.max(1, (now - firstSeen) / DAY_S);
}

/** How many of a node's errors the server holds: backend
 *  services/node_report_store.py ERRORS_KEPT. A list this long has turned
 *  over, and a count taken from it is a least. */
export const ERRORS_HELD = 64;

const WEEK_DAYS = 7;

/** The page's rows, in node_id order. `now` is epoch seconds. */
export function buildRows(
  sources: FleetDataSources,
  now: number,
): FleetDataRow[] {
  const reports = new Map((sources.reports ?? []).map((r) => [r.node_id, r]));
  const performance = new Map(
    (sources.performance ?? []).map((p) => [p.node_id, p]),
  );

  return sources.fleet.rows.map((row, i) => {
    const report = row.node_id ? reports.get(row.node_id) : undefined;
    const perf = row.node_id ? performance.get(row.node_id) : undefined;
    const node = row.node_ref ? sources.nodes?.[row.node_ref] : undefined;
    const stats = row.node_ref ? sources.analytics?.[row.node_ref] : undefined;
    const notes = row.node_id ? sources.notes?.nodes[row.node_id] : undefined;
    const errors = report?.errors ?? null;
    const open = sources.issues
      ? sources.issues.reduce<IssueCounts>(
          (counts, issue) => {
            const severity = SEVERITIES.find((s) => s === issue.severity);
            if (severity && issue.status === "Open" && issue.node_id === row.node_id) counts[severity] += 1;
            return counts;
          },
          { High: 0, Medium: 0, Low: 0, Info: 0 },
        )
      : null;
    const recent =
      errors?.filter((e) => Date.parse(e.at) / 1000 >= now - DAY_S) ?? null;
    const full = (errors?.length ?? 0) >= ERRORS_HELD;
    const week = errors?.filter((e) => Date.parse(e.at) / 1000 >= now - WEEK_DAYS * DAY_S) ?? null;
    // What the daily record counted on each of the last seven days, where it did.
    const counted = (sources.days ?? [])
      .slice(-WEEK_DAYS)
      .map((day) => (row.node_id ? day.nodes[row.node_id] : undefined))
      .filter((entry) => typeof entry?.errors_day === "number");
    const recorded = counted.reduce((sum, entry) => sum + (entry!.errors_day as number), 0);
    // A report not sent in the last day says what the node was doing then, not now.
    const reported = report?.received_at ? Date.parse(report.received_at) / 1000 : null;
    const current = reported === null || Number.isNaN(reported) || reported >= now - DAY_S;

    return {
      key: row.node_id ?? row.mender_device_id ?? `row-${i}`,
      nodeId: row.node_id,
      nodeRef: row.node_ref,
      systemName: text(notes?.system_name),
      owner: text(notes?.owner),
      contact: text(notes?.contact),
      type: text(notes?.type),
      note: text(notes?.note),
      connection: text(notes?.connection),
      ramGb: amount(notes?.ram_gb),
      powerW: amount(notes?.est_power_w),
      country: text(notes?.country),
      region: text(notes?.state),
      city: text(notes?.city),
      tracksPerDay: perDay(num(stats?.metrics?.total_tracks), row.first_seen_at, now),
      detectionsPerDay: perDay(num(stats?.metrics?.total_detections), row.first_seen_at, now),
      account: row.claim_email ?? row.contact_email,
      serverStatus: serverStatus(row, node, sources.nodes !== null, now),
      retired: text(notes?.type) === RETIRED || row.status === "retired",
      menderStatus: row.present === false ? "removed" : row.auth_status,
      firstOnline: row.first_seen_at,
      daysSinceFirstOnline:
        row.first_seen_at === null
          ? null
          : Math.max(0, Math.floor((now - row.first_seen_at) / DAY_S)),
      lastSeen: row.last_seen_at,
      availability24h: num(stats?.metrics?.availability_24h),
      availability7d: num(stats?.metrics?.availability_7d),
      // An external system sends no report to say what it is doing: its
      // state is that it is one.
      state:
        (current ? text(report?.state) : null) ?? (text(notes?.type) === EXTERNAL ? "external" : null),
      uptimeS: num(report?.uptime_s),
      tracks: num(stats?.metrics?.total_tracks),
      detections: num(stats?.metrics?.total_detections),
      areaSqMi: polygonAreaSqMi(stats?.empirical_coverage?.polygon),
      avgSnr: num(stats?.metrics?.avg_snr),
      rank: num(perf?.rank),
      errors24h: recent ? recent.length : null,
      errorsFloor: full && recent?.length === errors?.length,
      errorsWeek: week ? Math.max(recorded, week.length) : null,
      errorsWeekFloor:
        counted.some((entry) => !!entry!.errors_day_floor) ||
        (full && week?.length === errors?.length && counted.length < WEEK_DAYS),
      openIssues: open,
      worstSeverity: open ? (SEVERITIES.find((s) => open[s] > 0) ?? null) : null,
      lastError: recent?.length ? recent[recent.length - 1]!.message : null,
      errors: recent ?? [],
      // The node's own word first; Mender's artifact once the mirror has one.
      osVersion: text(report?.versions?.owl_os) ?? row.artifact_name,
      inventoryUpdated: row.inventory_updated_at,
      osUpdated: null,
      device: row.artifact_name,
      deviceType: row.device_type,
      errorsHeld: errors ?? [],
      blah2: text(report?.versions?.blah2_image),
      tracker: text(report?.versions?.retina_tracker),
      configVersion: num(report?.config_version),
      frequencyHz: num(node?.frequency),
      station: text(perf?.tower?.callsign),
      cpuPct: num(report?.health?.cpu_pct),
      tempC: num(report?.health?.temp_c),
      diskFreeMb: num(report?.health?.disk_free_mb),
      latitude: num(node?.location?.rx_lat),
      longitude: num(node?.location?.rx_lon),
      altitudeFt: num(node?.location?.rx_alt_ft),
    };
  });
}

/** The type of a radar that is not one of our nodes. */
export const EXTERNAL = "External";

/** The type a node is given to take it out of service. */
export const RETIRED = "Retired";

/** The header tiles' counts, over the nodes in service: a retired one is in
 *  none of them. */
export function summarise(every: readonly FleetDataRow[]) {
  const rows = every.filter((r) => !r.retired);
  const online = rows.filter((r) => r.serverStatus === "Online").length;
  const offline = rows.filter((r) => r.serverStatus === "Offline").length;
  const lab = rows.filter((r) => r.type === "Lab").length;
  return {
    lab,
    // Every node of ours that is not a lab's, a node of no type yet among
    // them. An external system is neither.
    field: rows.length - lab - rows.filter((r) => r.type === EXTERNAL).length,
    devices: rows.length,
    online,
    offline,
    newThisWeek: rows.filter(
      (r) => r.daysSinceFirstOnline !== null && r.daysSinceFirstOnline < 7,
    ).length,
    withErrors: rows.filter((r) => (r.errors24h ?? 0) > 0).length,
  };
}

/** A node's errors as a text file: a line an error, its time in UTC first. */
export function errorsText(row: FleetDataRow, takenAt: Date): string {
  const who = [row.owner, row.systemName].filter(Boolean).join(", ");
  return [
    `Errors in the last 24 hours: ${row.nodeId ?? row.key}${who ? ` (${who})` : ""}`,
    `Saved ${takenAt.toISOString()}`,
    "",
    ...row.errors.map((e) => `${e.at}\t${e.message}`),
    "",
  ].join("\n");
}
