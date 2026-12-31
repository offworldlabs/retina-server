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
import { SEVERITIES, isOpen, type FleetIssue } from "../fleetIssues/issues";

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
  /** What Mender knows about each device, where the page asked for it. */
  mender?: MenderDevice[] | null;
  failed: string[];
}

/** One device as Mender knows it, as a sender last reported it: backend
 *  core/fleet_mender.py. Times are ISO text. */
export interface MenderDevice {
  mender_device_id: string;
  node_id: string | null;
  status: string | null;
  last_checkin_at: string | null;
  inventory_updated_at: string | null;
  os_version: string | null;
  retina_node: string | null;
  artifact_name: string | null;
  device_type: string | null;
  update_poll_s: number | null;
  inventory_poll_s: number | null;
  deployments_failed: number | null;
  last_deployment_artifact: string | null;
  last_deployment_status: string | null;
  last_deployment_at: string | null;
  last_failure_artifact: string | null;
  last_failure_at: string | null;
  last_failure_reason: string | null;
  reported_at: string;
}

/** Where a value on the page came from:
 *  - `mender`: Mender, whose reading is the newer, or the only one.
 *  - `node`: the node's own report, which is the newer, or the only one.
 *  - `node-stale`, `stale`: the same two, while Mender's details for the node
 *    have stopped arriving. */
export type ValueSource = "mender" | "node" | "node-stale" | "stale";

/** What the server holds from Mender for a node: reported recently, reported
 *  but out of date, or nothing. */
export type MenderState = "fresh" | "stale" | "none";

/** How long after it was reported Mender's word on a device still stands. A
 *  sender reports once a day; this allows it one late run. */
export const MENDER_FRESH_S = 36 * 3600;

/** One source's word on a value, and when the node last gave it. */
export interface Reading {
  value: string | null;
  at: number | null;
}

/** The newer of Mender's reading and the node's own.
 *
 *  Both are the node speaking: its inventory, relayed by Mender and copied
 *  here once a day, and its heartbeat, every minute. So neither outranks the
 *  other, and the later one is what the node is running now. Preferring
 *  Mender's would show the old version for up to a day after every update.
 *  A reading with no time loses to one with a time; with no way to choose,
 *  the node's own stands. `otherSays` is the other source's value where it
 *  differs, for the dot's hover text: it is not an alarm. Whether the two
 *  truly disagree is for the nightly check, once Mender's copy has had two
 *  nights to catch up. */
export function newerReading(
  mender: Reading,
  state: MenderState,
  node: Reading,
): { value: string | null; source: ValueSource | null; otherSays: string | null } {
  const theirs = state === "none" ? null : mender.value;
  const own = node.value;
  if (!theirs && !own) return { value: null, source: null, otherSays: null };
  const stale = state === "stale";
  if (own && (!theirs || (node.at ?? -Infinity) >= (mender.at ?? -Infinity))) {
    return { value: own, source: stale ? "node-stale" : "node", otherSays: theirs && theirs !== own ? theirs : null };
  }
  return { value: theirs, source: stale ? "stale" : "mender", otherSays: own && own !== theirs ? own : null };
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
  /** How much of its radio's data the node processed over the last 24 hours. */
  radioShare24h: number | null;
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
  /** Where that came from, as for every value that has a `…Source`. */
  osSource: ValueSource | null;
  /** What the other source says the OS is, where it is not the one shown. */
  osOtherSays: string | null;
  /** The retina-node release: the node's software, apart from its OS. */
  retinaNode: string | null;
  retinaNodeSource: ValueSource | null;
  retinaNodeOtherSays: string | null;
  /** The last update Mender sent the node: what, how it ended, and when. */
  lastUpdate: string | null;
  lastUpdateStatus: string | null;
  lastUpdateAt: number | null;
  lastUpdateSource: ValueSource | null;
  /** How many of the node's updates have failed, and the last that did. */
  failedUpdates: number | null;
  lastFailure: string | null;
  lastFailureAt: number | null;
  /** When the node last asked Mender for an update. */
  menderCheckin: number | null;
  /** How often it asks for updates and sends its inventory, in seconds. */
  updatePollS: number | null;
  inventoryPollS: number | null;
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

/** ISO text as epoch seconds; null for none or for text that is not a time. */
const epoch = (at: string | null | undefined): number | null => {
  const ms = at ? Date.parse(at) : NaN;
  return Number.isNaN(ms) ? null : ms / 1000;
};

/** Each node's device in Mender. Where Mender holds several under one
 *  node_id, the accepted one it heard from last. */
function menderByNode(devices: MenderDevice[]): Map<string, MenderDevice> {
  const rank = (d: MenderDevice): [number, number] => [
    d.status === "accepted" ? 1 : 0,
    epoch(d.last_checkin_at) ?? 0,
  ];
  const chosen = new Map<string, MenderDevice>();
  for (const device of devices) {
    if (!device.node_id) continue;
    const held = chosen.get(device.node_id);
    const [a, b] = [rank(device), held ? rank(held) : [-1, -1]];
    if (a[0] > b[0]! || (a[0] === b[0] && a[1] > b[1]!)) chosen.set(device.node_id, device);
  }
  return chosen;
}

/** The fleet row of a node only Mender knows: never heard from by the server. */
function menderOnlyRow(nodeId: string, device: MenderDevice): AdminFleetRow {
  return {
    node_id: nodeId,
    presence: "mender_only",
    node_ref: null,
    status: null,
    first_seen_at: null,
    last_seen_at: null,
    radio_share_24h: null,
    claim_email: null,
    claim_verified: null,
    contact_email: null,
    email_state: "none",
    mender_device_id: device.mender_device_id,
    auth_status: device.status,
    device_type: device.device_type,
    artifact_name: device.artifact_name,
    inventory_updated_at: epoch(device.inventory_updated_at),
    present: true,
    never_registered: true,
    snapshot_issue: null,
  };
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

  const mender = menderByNode(sources.mender ?? []);
  // A device Mender has that the server has no row for is still a node, for
  // as long as Mender goes on reporting it. Rows are never deleted, so one
  // that has stopped being reported is a device removed from Mender (or a
  // sender that has stopped), and nothing else says the node exists.
  const listed = new Set(sources.fleet.rows.map((row) => row.node_id));
  const menderOnly = [...mender.entries()]
    .filter(([nodeId, device]) => !listed.has(nodeId) && now - (epoch(device.reported_at) ?? 0) <= MENDER_FRESH_S)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([nodeId, device]) => menderOnlyRow(nodeId, device));

  return [...sources.fleet.rows, ...menderOnly].map((row, i) => {
    const report = row.node_id ? reports.get(row.node_id) : undefined;
    const device = row.node_id ? mender.get(row.node_id) : undefined;
    const held: MenderState = !device
      ? "none"
      : now - (epoch(device.reported_at) ?? 0) <= MENDER_FRESH_S
        ? "fresh"
        : "stale";
    const source = held === "none" ? null : held === "fresh" ? "mender" : "stale";
    // When each last heard it from the node: Mender at the node's last
    // inventory, the server at its last heartbeat.
    const menderAt = epoch(device?.inventory_updated_at);
    const nodeAt = epoch(report?.received_at);
    const os = newerReading(
      { value: text(device?.os_version), at: menderAt },
      held,
      { value: text(report?.versions?.owl_os), at: nodeAt },
    );
    const retinaNode = newerReading(
      { value: text(device?.retina_node), at: menderAt },
      held,
      { value: text(report?.versions?.retina_node), at: nodeAt },
    );
    const perf = row.node_id ? performance.get(row.node_id) : undefined;
    const node = row.node_ref ? sources.nodes?.[row.node_ref] : undefined;
    const stats = row.node_ref ? sources.analytics?.[row.node_ref] : undefined;
    const notes = row.node_id ? sources.notes?.nodes[row.node_id] : undefined;
    const errors = report?.errors ?? null;
    const open = sources.issues
      ? sources.issues.reduce<IssueCounts>(
          (counts, issue) => {
            const severity = SEVERITIES.find((s) => s === issue.severity);
            if (severity && isOpen(issue) && issue.node_id === row.node_id) counts[severity] += 1;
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
      menderStatus: row.present === false ? "removed" : (row.auth_status ?? text(device?.status)),
      firstOnline: row.first_seen_at,
      daysSinceFirstOnline:
        row.first_seen_at === null
          ? null
          : Math.max(0, Math.floor((now - row.first_seen_at) / DAY_S)),
      lastSeen: row.last_seen_at,
      availability24h: num(stats?.metrics?.availability_24h),
      availability7d: num(stats?.metrics?.availability_7d),
      radioShare24h: num(row.radio_share_24h),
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
      // The newer of Mender's word and the node's own, then the artifact the
      // mirror last saw.
      osVersion: os.value ?? row.artifact_name,
      osSource: os.source ?? (row.artifact_name ? "mender" : null),
      osOtherSays: os.otherSays,
      retinaNode: retinaNode.value,
      retinaNodeSource: retinaNode.source,
      retinaNodeOtherSays: retinaNode.otherSays,
      lastUpdate: text(device?.last_deployment_artifact),
      lastUpdateStatus: text(device?.last_deployment_status),
      lastUpdateAt: epoch(device?.last_deployment_at),
      lastUpdateSource: device?.last_deployment_artifact ? source : null,
      failedUpdates: num(device?.deployments_failed),
      lastFailure:
        [text(device?.last_failure_artifact), text(device?.last_failure_reason)].filter(Boolean).join(": ") || null,
      lastFailureAt: epoch(device?.last_failure_at),
      menderCheckin: epoch(device?.last_checkin_at),
      updatePollS: num(device?.update_poll_s),
      inventoryPollS: num(device?.inventory_poll_s),
      inventoryUpdated: row.inventory_updated_at ?? epoch(device?.inventory_updated_at),
      osUpdated: null,
      device: row.artifact_name ?? text(device?.artifact_name),
      deviceType: row.device_type ?? text(device?.device_type),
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

/** How a Mender status reads, in the colours the severities have: "ok" for
 *  the one expected, "low" for a device still on its way in, "medium" for one
 *  Mender will not trust, "high" for one turned away or gone. A retired
 *  node's leaving Mender is expected, so that is "quiet". Null for a status
 *  this does not know, which is left plain. */
export type MenderTone = "ok" | "low" | "medium" | "high" | "quiet";

export function menderTone(status: string | null, retired: boolean): MenderTone | null {
  switch (status?.toLowerCase()) {
    case "accepted":
      return "ok";
    case "pending":
    case "preauthorized":
      return "low";
    case "ambiguous":
      return "medium";
    case "rejected":
      return "high";
    case "removed":
      return retired ? "quiet" : "high";
    default:
      return null;
  }
}
