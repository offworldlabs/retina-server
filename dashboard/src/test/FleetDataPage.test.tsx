import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({
  api: {
    adminFleet: vi.fn(),
    adminNodeReports: vi.fn(),
    nodes: vi.fn(),
    analytics: vi.fn(),
    adminFleetPerformance: vi.fn(),
    adminFleetData: vi.fn(),
    adminFleetIssues: vi.fn(),
    adminFleetHistory: vi.fn(),
    adminFleetMender: vi.fn(),
    adminUpdateFleetData: vi.fn(),
  },
}));

import { api } from "../api/client";
import { forgetKept } from "../pages/admin/fleetData/kept";
import FleetDataPage from "../pages/admin/FleetDataPage";
import { consoleRoutes } from "../routes";
import {
  MENDER_FRESH_S,
  buildRows,
  errorsText,
  menderTone,
  polygonAreaSqMi,
  newerReading,
  summarise,
  type FleetDataSources,
  type MenderDevice,
} from "../pages/admin/fleetData/fleetData";
import { loadFleetData } from "../pages/admin/fleetData/load";
import { fleetFileName, fleetSheet } from "../pages/admin/fleetData/exportSheet";
import { columnName, workbook, zip } from "../pages/admin/fleetData/xlsx";
import type { AdminFleet, AdminFleetRow } from "../types";

const NOW = new Date("2026-12-07T12:00:00Z");
const now = NOW.getTime() / 1000;
const DAY = 86_400;

const BLANK: AdminFleetRow = {
  node_id: null,
  presence: "registry_only",
  node_ref: null,
  status: "active",
  first_seen_at: null,
  last_seen_at: null,
  radio_share_24h: null,
  claim_email: null,
  claim_verified: null,
  contact_email: null,
  email_state: "none",
  mender_device_id: null,
  auth_status: null,
  device_type: null,
  artifact_name: null,
  inventory_updated_at: null,
  present: null,
  never_registered: false,
  snapshot_issue: null,
};

const UP: AdminFleetRow = {
  ...BLANK,
  node_id: "ret1111",
  node_ref: "nde1111",
  first_seen_at: now - 100 * DAY,
  last_seen_at: now - 30,
  radio_share_24h: 0.0982,
  claim_email: "ada@example.com",
  email_state: "claimed_verified",
};
const DOWN: AdminFleetRow = { ...BLANK, node_id: "ret2222", node_ref: "nde2222", first_seen_at: now - 3 * DAY, last_seen_at: now - 9 * DAY };
const RETIRED: AdminFleetRow = { ...BLANK, node_id: "ret3333", node_ref: "nde3333", status: "retired" };

const FLEET: AdminFleet = {
  mirror: {
    last_snapshot_at: null,
    age_s: null,
    max_age_s: 300,
    stale: true,
    stale_reason: "no snapshot yet",
    generated_at: null,
    source: null,
    device_count: null,
    mender_source: "api",
  },
  counts: { both: 0, registry_only: 3, mender_only: 0 },
  rows: [UP, DOWN, RETIRED],
};

/** A device as Mender knows it, reported ten minutes ago. */
const mender = (node_id: string | null, more: Partial<MenderDevice> = {}): MenderDevice => ({
  mender_device_id: `dev-${node_id}`,
  node_id,
  status: "accepted",
  last_checkin_at: new Date((now - 600) * 1000).toISOString(),
  inventory_updated_at: new Date((now - 900) * 1000).toISOString(),
  os_version: "v0.20.0",
  retina_node: "retina-node-v0.4.9.0",
  artifact_name: "owl-os-pi5-v0.20.0",
  device_type: "pi5-v3-arm64",
  update_poll_s: 60,
  inventory_poll_s: 600,
  deployments_failed: 1,
  last_deployment_artifact: "owl-os-pi5-v0.20.0",
  last_deployment_status: "success",
  last_deployment_at: "2026-11-29T17:45:26Z",
  last_failure_artifact: "retina-node-v0.4.3.0",
  last_failure_at: "2026-08-10T09:00:00Z",
  last_failure_reason: "Unexpected status code while fetching artifact",
  reported_at: new Date((now - 600) * 1000).toISOString(),
  ...more,
});

const SOURCES: FleetDataSources = {
  fleet: FLEET,
  reports: [
    {
      node_id: "ret1111",
      state: "streaming",
      uptime_s: 5 * DAY,
      config_version: 16,
      health: { cpu_pct: 40.4, temp_c: 50.1, disk_free_mb: 15_600 },
      versions: { owl_os: "", retina_node: "", blah2_image: "v0.9.0", retina_tracker: "v0.7.0" },
      errors: [
        { at: new Date((now - 2 * DAY) * 1000).toISOString(), message: "old" },
        { at: new Date((now - 3600) * 1000).toISOString(), message: "POST unreachable" },
      ],
    },
  ],
  nodes: {
    nde1111: { status: "active", frequency: 213_000_000, location: { rx_lat: 42.2385, rx_lon: -72.6912, rx_alt_ft: 318.2 } },
    nde2222: { status: "disconnected", frequency: 539_000_000 },
  },
  analytics: {
    nde1111: {
      metrics: { availability_24h: 0.9931, availability_7d: 0.6455, total_tracks: 776_777, total_detections: 37_019_438, avg_snr: 8.04 },
      empirical_coverage: { polygon: [[0, 0], [0, 1], [1, 1], [1, 0]] },
    },
  },
  performance: [
    {
      node_id: "ret1111",
      rank: 8,
      rank_status: null,
      system_constant_db: null,
      system_constant_sigma_db: null,
      system_constant_bound: null,
      threshold_db: null,
      pd_ceiling: null,
      tag_delay_residual_mad_us: null,
      delay_residual_source: null,
      opportunities: null,
      detections: null,
      window: null,
      tower: { callsign: "WGBY-TV", eirp_dbm: null, status: null },
    },
  ],
  notes: {
    nodes: {
      ret1111: {
        system_name: "Birchwood B",
        owner: "Ada",
        contact: "N/A",
        type: "Field Test",
        note: "On the barn roof",
        connection: "Wi-Fi",
        ram_gb: "4",
        est_power_w: "7.5",
        country: "United States",
        state: "Vermont",
        city: "Burlington",
      },
      ret2222: { type: "Lab" },
    },
    types: ["Field Test", "Customer", "Lab", "TBD"],
  },
  failed: [],
};

// Three open on the first node and one closed, which is not counted.
const ISSUES = [
  { id: "a", node_id: "ret1111", issue: "Tracker: needs tuning", severity: "Low", status: "Open" },
  { id: "b", node_id: "ret1111", issue: "No name tag", severity: "Low", status: "Open" },
  { id: "c", node_id: "ret1111", issue: "Offline", severity: "Medium", status: "Open" },
  { id: "d", node_id: "ret1111", issue: "Dev build", severity: "High", status: "Closed" },
];

// Each test opens its page as for the first time.
beforeEach(() => forgetKept());

describe("the Fleet Data rows", () => {
  const rows = buildRows(SOURCES, now);
  const [up, down, retired] = rows;

  it("has one row per node of the fleet read, in its order", () => {
    expect(rows.map((r) => r.nodeId)).toEqual(["ret1111", "ret2222", "ret3333"]);
  });

  it("reads the server status off the node list, and the registry for a retired node", () => {
    expect(up!.serverStatus).toBe("Online");
    expect(down!.serverStatus).toBe("Offline");
    expect(retired!.serverStatus).toBe("Retired");
  });

  it("falls back to how lately a node was seen when the node list could not be read", () => {
    const [seen, stale] = buildRows({ ...SOURCES, nodes: null }, now);
    expect(seen!.serverStatus).toBe("Online");
    expect(stale!.serverStatus).toBe("Offline");
  });

  it("joins the heartbeat by node_id and the analytics by node_ref", () => {
    expect(up).toMatchObject({
      account: "ada@example.com",
      daysSinceFirstOnline: 100,
      state: "streaming",
      blah2: "v0.9.0",
      tracker: "v0.7.0",
      configVersion: 16,
      tracks: 776_777,
      availability24h: 0.9931,
      frequencyHz: 213_000_000,
      station: "WGBY-TV",
      rank: 8,
      latitude: 42.2385,
    });
  });

  it("carries what an operator wrote down, and nothing for a node with no entry", () => {
    expect(up).toMatchObject({ systemName: "Birchwood B", owner: "Ada", contact: "N/A", type: "Field Test", note: "On the barn roof" });
    expect(down).toMatchObject({ systemName: null, owner: null, type: "Lab" });
    expect(retired).toMatchObject({ systemName: null, type: null });
  });

  it("leaves the hand-kept fields unknown when they could not be read", () => {
    const [row] = buildRows({ ...SOURCES, notes: null }, now);
    expect(row).toMatchObject({ systemName: null, type: null, account: "ada@example.com" });
  });

  it("carries what the node is and where it sits, the numbers as numbers", () => {
    expect(up).toMatchObject({ connection: "Wi-Fi", ramGb: 4, powerW: 7.5, country: "United States", region: "Vermont", city: "Burlington" });
    expect(down).toMatchObject({ connection: null, ramGb: null, powerW: null, country: null });
  });

  it("averages the running totals over the days since the node first came online", () => {
    // 100 days online.
    expect(up!.tracksPerDay).toBeCloseTo(7767.77, 2);
    expect(up!.detectionsPerDay).toBeCloseTo(370194.38, 2);
    expect(down!.tracksPerDay).toBeNull();
  });

  it("counts only the last day's errors, and keeps the latest", () => {
    expect(up!.errors24h).toBe(1);
    expect(up!.lastError).toBe("POST unreachable");
  });

  describe("a node's errors", () => {
    const at = (ago: number) => new Date((now - ago) * 1000).toISOString();
    const withErrors = (errors: { at: string; message: string }[], days: FleetDataSources["days"] = null) =>
      buildRows({ ...SOURCES, reports: [{ ...SOURCES.reports![0]!, errors }], days }, now)[0]!;
    const many = (count: number, ago: number) => Array.from({ length: count }, () => ({ at: at(ago), message: "x" }));

    it("is an exact count while the server holds fewer than it keeps", () => {
      expect(up).toMatchObject({ errors24h: 1, errorsFloor: false, errorsWeek: 2, errorsWeekFloor: false });
      expect(withErrors(many(63, 60))).toMatchObject({ errors24h: 63, errorsFloor: false });
    });

    it("is a least once every error held is inside the day", () => {
      expect(withErrors(many(64, 60))).toMatchObject({ errors24h: 64, errorsFloor: true, errorsWeekFloor: true });
      // Held to the full, but reaching back past the day: the day's count is all of them.
      const older = [...many(4, 2 * DAY), ...many(60, 60)];
      expect(withErrors(older)).toMatchObject({ errors24h: 60, errorsFloor: false, errorsWeek: 64, errorsWeekFloor: true });
    });

    it("adds up the daily record's counts for the week, where there are any", () => {
      const day = (date: string, entry: Record<string, unknown>) => ({ date, nodes: { ret1111: entry } });
      const days = [
        day("2026-11-29", { errors_day: 1000 }),
        ...["30", "01", "02", "03", "04", "05"].map((d, i) => day(`2026-1${i ? 2 : 1}-${d}`, { errors_day: 50 })),
        day("2026-12-06", { state: "ok" }),
        day("2026-12-07", { errors_day: 90 }),
      ];
      // The last seven days on record, the one with no count left out: 5 x 50 + 90.
      expect(withErrors(many(64, 60), days)).toMatchObject({ errorsWeek: 340, errorsWeekFloor: true });
      const floored = [...days.slice(0, -1), day("2026-12-07", { errors_day: 90, errors_day_floor: 1 })];
      expect(withErrors(many(3, 60), floored)).toMatchObject({ errorsWeek: 340, errorsWeekFloor: true });
      expect(withErrors(many(3, 60), days)).toMatchObject({ errorsWeek: 340, errorsWeekFloor: false });
    });
  });

  it("does not say what a node is doing from a report older than a day", () => {
    const stale = { ...SOURCES.reports![0]!, received_at: new Date((now - 2 * DAY) * 1000).toISOString() };
    const fresh = { ...stale, received_at: new Date((now - 60) * 1000).toISOString() };
    expect(buildRows({ ...SOURCES, reports: [stale] }, now)[0]!.state).toBeNull();
    expect(buildRows({ ...SOURCES, reports: [fresh] }, now)[0]!.state).toBe("streaming");
    expect(up!.state).toBe("streaming");
  });

  it("leaves a node no source spoke of unknown, never zero", () => {
    expect(down).toMatchObject({ state: null, tracks: null, errors24h: null, cpuPct: null, areaSqMi: null });
  });

  it("takes an empty version from the heartbeat as not reported, and Mender's artifact in its place", () => {
    expect(up!.osVersion).toBeNull();
    const withMender = { ...FLEET, rows: [{ ...UP, artifact_name: "owl-os-pi5-v0.20.0", auth_status: "accepted" }] };
    const [row] = buildRows({ ...SOURCES, fleet: withMender }, now);
    expect(row!.osVersion).toBe("owl-os-pi5-v0.20.0");
    expect(row!.menderStatus).toBe("accepted");
  });

  describe("which of Mender's reading and the node's own is shown", () => {
    const at = (value: string | null, when: number | null) => ({ value, at: when });

    it("is the newer of the two, and says what the other one says where it differs", () => {
      // The node updated after Mender's daily copy was taken: the node's is right.
      expect(newerReading(at("v1", 100), "fresh", at("v2", 200))).toEqual({
        value: "v2",
        source: "node",
        otherSays: "v1",
      });
      expect(newerReading(at("v2", 200), "fresh", at("v1", 100))).toEqual({
        value: "v2",
        source: "mender",
        otherSays: "v1",
      });
      expect(newerReading(at("v2", 100), "fresh", at("v2", 200)).otherSays).toBeNull();
    });

    it("is whichever one there is, where only one has spoken", () => {
      expect(newerReading(at("v2", 100), "fresh", at(null, 200))).toMatchObject({ value: "v2", source: "mender" });
      expect(newerReading(at(null, 200), "fresh", at("v1", 100))).toMatchObject({ value: "v1", source: "node" });
      expect(newerReading(at("v2", 100), "none", at("v1", 50))).toMatchObject({ value: "v1", source: "node" });
      expect(newerReading(at(null, null), "none", at(null, null))).toEqual({
        value: null,
        source: null,
        otherSays: null,
      });
    });

    it("takes a reading with a time over one without, and the node's own where neither has one", () => {
      expect(newerReading(at("v2", null), "fresh", at("v1", 100))).toMatchObject({ value: "v1", source: "node" });
      expect(newerReading(at("v2", 100), "fresh", at("v1", null))).toMatchObject({ value: "v2", source: "mender" });
      expect(newerReading(at("v2", null), "fresh", at("v1", null))).toMatchObject({ value: "v1", source: "node" });
    });

    it("marks either as shown while Mender's details are out of date", () => {
      expect(newerReading(at("v2", 100), "stale", at("v1", 200))).toMatchObject({ value: "v1", source: "node-stale" });
      expect(newerReading(at("v2", 300), "stale", at("v1", 200))).toMatchObject({ value: "v2", source: "stale" });
      expect(newerReading(at("v2", 100), "stale", at(null, null))).toMatchObject({ value: "v2", source: "stale" });
    });

    it("shows the node's version after an update, not Mender's day-old copy of the one before", () => {
      // Mender last heard the node's inventory 15 minutes ago; the heartbeat is a minute old.
      const reports = [
        {
          ...SOURCES.reports![0]!,
          received_at: new Date((now - 60) * 1000).toISOString(),
          versions: { owl_os: "v0.21.0", retina_node: "retina-node-v0.4.9.0" },
        },
      ];
      const [row] = buildRows({ ...SOURCES, reports, mender: [mender("ret1111")] }, now);
      expect(row).toMatchObject({ osVersion: "v0.21.0", osSource: "node", osOtherSays: "v0.20.0" });
      // They agree on retina-node, so nothing is carried for it.
      expect(row).toMatchObject({ retinaNode: "retina-node-v0.4.9.0", retinaNodeOtherSays: null });
    });

    it("shows Mender's where the heartbeat is the older, as for a node that has gone quiet", () => {
      const reports = [
        {
          ...SOURCES.reports![0]!,
          received_at: new Date((now - 7200) * 1000).toISOString(),
          versions: { owl_os: "v0.19.0", retina_node: "" },
        },
      ];
      const [row] = buildRows({ ...SOURCES, reports, mender: [mender("ret1111")] }, now);
      expect(row).toMatchObject({ osVersion: "v0.20.0", osSource: "mender", osOtherSays: "v0.19.0" });
    });
  });

  it("reads a node's versions and its last update from Mender", () => {
    const [row] = buildRows({ ...SOURCES, mender: [mender("ret1111")] }, now);
    expect(row).toMatchObject({
      osVersion: "v0.20.0",
      osSource: "mender",
      retinaNode: "retina-node-v0.4.9.0",
      retinaNodeSource: "mender",
      lastUpdate: "owl-os-pi5-v0.20.0",
      lastUpdateStatus: "success",
      lastUpdateAt: Date.parse("2026-11-29T17:45:26Z") / 1000,
      lastUpdateSource: "mender",
      failedUpdates: 1,
      lastFailure: "retina-node-v0.4.3.0: Unexpected status code while fetching artifact",
      menderCheckin: now - 600,
      updatePollS: 60,
      inventoryPollS: 600,
      menderStatus: "accepted",
      device: "owl-os-pi5-v0.20.0",
      deviceType: "pi5-v3-arm64",
    });
  });

  it("marks what it shows as out of date once Mender's details stop arriving", () => {
    const old = new Date((now - MENDER_FRESH_S - 60) * 1000).toISOString();
    const reports = [
      {
        ...SOURCES.reports![0]!,
        received_at: new Date((now - 60) * 1000).toISOString(),
        versions: { owl_os: "v0.21.0", retina_node: "" },
      },
    ];
    const [row] = buildRows({ ...SOURCES, reports, mender: [mender("ret1111", { reported_at: old })] }, now);
    expect(row).toMatchObject({ osVersion: "v0.21.0", osSource: "node-stale" });
    // The node did not say, so Mender's old word stands, marked as such.
    expect(row).toMatchObject({ retinaNode: "retina-node-v0.4.9.0", retinaNodeSource: "stale" });
    expect(row!.lastUpdateSource).toBe("stale");
  });

  it("takes the accepted device Mender heard from last where it holds several for a node", () => {
    const devices = [
      mender("ret1111", { mender_device_id: "a", os_version: "old", last_checkin_at: "2026-12-01T00:00:00Z" }),
      mender("ret1111", { mender_device_id: "b", os_version: "new" }),
      mender("ret1111", { mender_device_id: "c", os_version: "rejected", status: "rejected" }),
    ];
    expect(buildRows({ ...SOURCES, mender: devices }, now)[0]!.osVersion).toBe("new");
  });

  it("adds a node only Mender knows as not registered, after the server's own", () => {
    const rows = buildRows({ ...SOURCES, mender: [mender("ret9c0d1e2f"), mender(null)] }, now);
    expect(rows.map((r) => r.nodeId)).toEqual(["ret1111", "ret2222", "ret3333", "ret9c0d1e2f"]);
    expect(rows[3]).toMatchObject({ serverStatus: "Not registered", menderStatus: "accepted", osVersion: "v0.20.0" });
  });

  it("drops a node only Mender knows once Mender has stopped reporting it", () => {
    // Rows are never deleted on the server, so a device removed from Mender
    // would otherwise stay listed, as accepted, for good.
    const gone = new Date((now - MENDER_FRESH_S - 60) * 1000).toISOString();
    const rows = buildRows(
      { ...SOURCES, mender: [mender("ret9c0d1e2f", { reported_at: gone }), mender("ret1111", { reported_at: gone })] },
      now,
    );
    expect(rows.map((r) => r.nodeId)).toEqual(["ret1111", "ret2222", "ret3333"]);
    // A node the server has keeps its row, and its out-of-date Mender values.
    expect(rows[0]).toMatchObject({ osVersion: "v0.20.0", osSource: "stale" });
  });

  it("counts each node's open issues by severity, and names the worst", () => {
    const [first, second] = buildRows({ ...SOURCES, issues: ISSUES }, now);
    expect(first!.openIssues).toEqual({ High: 0, Medium: 1, Low: 2, Info: 0 });
    expect(first!.worstSeverity).toBe("Medium");
    expect(second!.openIssues).toEqual({ High: 0, Medium: 0, Low: 0, Info: 0 });
    expect(second!.worstSeverity).toBeNull();
    expect(rows[0]!.openIssues).toBeNull();
  });

  it("gives an external system, which sends no report, the state external", () => {
    const notes = { ...SOURCES.notes!, nodes: { ...SOURCES.notes!.nodes, ret2222: { type: "External" } } };
    const external = buildRows({ ...SOURCES, notes }, now).find((r) => r.nodeId === "ret2222")!;
    expect(external.state).toBe("external");
    // A node that reports keeps its own word, whatever its type.
    expect(rows[0]!.state).not.toBe("external");
  });

  it("counts the header tiles", () => {
    // The retired third node is in none of them.
    expect(summarise(rows)).toEqual({ devices: 2, online: 1, offline: 1, field: 1, lab: 1, newThisWeek: 1, withErrors: 1 });
  });
});

describe("where the page is served", () => {
  const paths = (isAdmin: boolean) => consoleRoutes(isAdmin, { syntheticFleet: false }).map((r) => r.path);

  it("is on the admin console, behind its sign-in", () => {
    expect(paths(true)).toContain("/fleet-data");
  });

  it("is not on the public node dashboard", () => {
    expect(paths(false)).not.toContain("/fleet-data");
  });
});

describe("the Excel sheet", () => {
  const rows = buildRows(SOURCES, now);
  const sheet = fleetSheet(rows, NOW);
  const at = (header: string) => sheet.headers.indexOf(header);

  it("has a column a field, owner and system name apart", () => {
    expect(sheet.headers.slice(0, 4)).toEqual(["Node ID", "Owner", "System Name", "Server ID"]);
    expect(sheet.rows[0]!.slice(0, 4)).toEqual(["ret1111", "Ada", "Birchwood B", "nde1111"]);
    expect(sheet.frozenColumns).toBe(3);
  });

  it("carries every error behind a node's count, its time first", () => {
    const listed = sheet.rows[0]![at("Latest Errors (24 h, up to 64)")] as string;
    expect(listed).toBe(`${rows[0]!.errors[0]!.at.slice(0, 19).replace("T", " ")} UTC  POST unreachable`);
    expect(sheet.rows[1]![at("Latest Errors (24 h, up to 64)")]).toBeNull();
  });

  it("covers a week of errors when asked, and says so in its headers and its name", () => {
    const old = { at: new Date((now - 3 * 86400) * 1000).toISOString(), message: "older" };
    const held = rows.map((r, i) => (i === 0 ? { ...r, errorsHeld: [old, ...r.errors], errorsWeek: 2 } : r));
    const week = fleetSheet(held, NOW, 7);
    const col = (header: string) => week.headers.indexOf(header);
    expect(col("Errors (24 h)")).toBe(-1);
    expect(week.rows[0]![col("Errors (7 d)")]).toBe(2);
    expect((week.rows[0]![col("Latest Errors (7 d, up to 64)")] as string).split("\n")).toHaveLength(2);
    expect(week.title).toContain("errors over the last 7 days");
    expect(fleetFileName(NOW, 7)).toMatch(/_7d\.xlsx$/);
    // Today's keeps to the last 24 hours.
    expect(fleetSheet(held, NOW).rows[0]![at("Errors (24 h)")]).toBe(1);
  });

  it("gives the latest error of the span the sheet covers", () => {
    const old = { at: new Date((now - 3 * 86400) * 1000).toISOString(), message: "older" };
    // A node whose only error was three days ago.
    const quiet = rows.map((r, i) => (i === 0 ? { ...r, errors: [], errors24h: 0, lastError: null, errorsHeld: [old] } : r));
    const week = fleetSheet(quiet, NOW, 7);
    expect(week.rows[0]![week.headers.indexOf("Latest Error")]).toBe("older");
    expect(week.rows[0]![week.headers.indexOf("Latest Errors (7 d, up to 64)")]).toContain("older");
    expect(fleetSheet(quiet, NOW).rows[0]![at("Latest Error")]).toBeNull();
    // With one today as well, both sheets give today's.
    const held = rows.map((r, i) => (i === 0 ? { ...r, errorsHeld: [old, ...r.errors] } : r));
    expect(fleetSheet(held, NOW, 7).rows[0]![at("Latest Error")]).toBe("POST unreachable");
    expect(fleetSheet(held, NOW).rows[0]![at("Latest Error")]).toBe("POST unreachable");
  });

  it("has Mender's device and device type, and the inventory's time apart from the OS's", () => {
    for (const header of ["OS Updated (UTC)", "Inventory Updated (UTC)", "Device", "Device Type"]) {
      expect(at(header)).toBeGreaterThan(-1);
    }
    expect(at("Inventory Updated (UTC)")).toBe(at("OS Updated (UTC)") + 1);
  });

  it("groups its columns as the page does, across every one of them", () => {
    expect(sheet.groups.map((g) => g.name)).toEqual(["System", "Connectivity", "Issues", "Node Settings", "Tracker", "Software", "Location"]);
    expect(sheet.groups.reduce((sum, g) => sum + g.span, 0)).toBe(sheet.headers.length);
    for (const row of sheet.rows) expect(row).toHaveLength(sheet.headers.length);
  });

  it("writes a count the server could not hold all of as a least", () => {
    const capped = rows.map((r, i) =>
      i === 0 ? { ...r, errors24h: 64, errorsFloor: true, errorsWeek: 410, errorsWeekFloor: true } : r,
    );
    expect(fleetSheet(capped, NOW).rows[0]![at("Errors (24 h)")]).toBe("64+");
    const week = fleetSheet(capped, NOW, 7);
    expect(week.rows[0]![week.headers.indexOf("Errors (7 d)")]).toBe("410+");
    const exact = rows.map((r, i) => (i === 0 ? { ...r, errorsWeek: 410 } : r));
    expect(fleetSheet(exact, NOW, 7).rows[0]![week.headers.indexOf("Errors (7 d)")]).toBe(410);
  });

  it("writes numbers as numbers and moments as dates", () => {
    const [up, down] = sheet.rows;
    expect(up![at("% Online (24 h)")]).toBe(99.3);
    expect(up![at("Radio data processed (%)")]).toBe(9.8);
    expect(up![at("MHz")]).toBe(213);
    expect(up![at("Disk Free (GB)")]).toBe(15.2);
    expect(up![at("Last Seen (UTC)")]).toEqual(new Date("2026-12-07T11:59:30Z"));
    expect(down![at("Tracks (all time)")]).toBeNull();
  });

  it("says when it was taken, in its title and its file name", () => {
    expect(sheet.title).toBe("Offworld fleet data, snapshot taken 2026-12-07 12:00 UTC, 3 nodes");
    expect(fleetFileName(NOW)).toBe("fleet_data_2026-12-07_1200.xlsx");
  });

  it("names columns as Excel does", () => {
    expect([0, 25, 26, 27, 701, 702].map(columnName)).toEqual(["A", "Z", "AA", "AB", "ZZ", "AAA"]);
  });

  it("is a zip of the parts a workbook needs, each stored whole", () => {
    const bytes = workbook(sheet);
    const text = new TextDecoder().decode(bytes);
    expect(Array.from(bytes.slice(0, 4))).toEqual([0x50, 0x4b, 0x03, 0x04]);
    for (const part of ["[Content_Types].xml", "_rels/.rels", "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml"]) {
      expect(text).toContain(part);
    }
    expect(text).toContain("<t xml:space=\"preserve\">Birchwood B</t>");
    expect(text).toContain('<pane xSplit="3" ySplit="3" topLeftCell="D4"');
  });

  it("writes a moment as a date Excel can sort, shown in UTC to the minute", () => {
    const text = new TextDecoder().decode(
      workbook({
        name: "S",
        title: "t",
        groups: [{ name: "G", span: 2 }],
        headers: ["When", "Never"],
        rows: [[new Date("2026-12-14T12:00:00Z"), new Date("nonsense")]],
        frozenColumns: 1,
      }),
    );
    // 2026-12-14 is day 46,370 as Excel counts, and noon is half of one.
    expect(text).toContain('<c r="A4" s="3"><v>46370.5</v></c>');
    expect(text).not.toContain('r="B4"');
    expect(text).toContain('<numFmt numFmtId="164" formatCode="yyyy\\-mm\\-dd\\ hh:mm"/>');
    expect(text).toContain('<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>');
  });

  it("escapes what XML would read as markup", () => {
    const text = new TextDecoder().decode(
      workbook({ name: "S", title: "a < b & c", groups: [{ name: "G", span: 1 }], headers: ["H"], rows: [['"x"\u0001']], frozenColumns: 1 }),
    );
    expect(text).toContain("a &lt; b &amp; c");
    expect(text).toContain("&quot;x&quot;</t>");
  });

  it("checksums each file as zip readers expect", () => {
    // The CRC-32 of "123456789" is the check value every implementation quotes.
    const bytes = zip([{ name: "a", data: new TextEncoder().encode("123456789") }]);
    expect(new DataView(bytes.buffer).getUint32(14, true)).toBe(0xcbf43926);
  });
});

describe("a Mender status's colour", () => {
  it("is green for the one expected and worse as it gets less so", () => {
    expect(menderTone("accepted", false)).toBe("ok");
    expect(menderTone("pending", false)).toBe("low");
    expect(menderTone("preauthorized", false)).toBe("low");
    expect(menderTone("ambiguous", false)).toBe("medium");
    expect(menderTone("rejected", false)).toBe("high");
  });

  it("is red for a node gone from Mender that is still expected, and grey for a retired one", () => {
    expect(menderTone("removed", false)).toBe("high");
    expect(menderTone("removed", true)).toBe("quiet");
    expect(menderTone("accepted", true)).toBe("ok");
  });

  it("is none for no status or one it does not know", () => {
    expect(menderTone(null, false)).toBeNull();
    expect(menderTone("something new", false)).toBeNull();
  });
});

describe("the coverage area", () => {
  it("is the polygon's area in square miles", () => {
    // One degree by one degree at the equator: about 111.2 km a side.
    const area = polygonAreaSqMi([[0, 0], [0, 1], [1, 1], [1, 0]]);
    expect(area).toBeGreaterThan(4_770);
    expect(area).toBeLessThan(4_780);
  });

  it("is unknown for fewer than three corners", () => {
    expect(polygonAreaSqMi([[0, 0], [0, 1]])).toBeNull();
    expect(polygonAreaSqMi(null)).toBeNull();
  });
});

describe("the Fleet Data page", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW });
    vi.mocked(api.adminFleet).mockResolvedValue(FLEET);
    vi.mocked(api.adminNodeReports).mockResolvedValue(SOURCES.reports);
    vi.mocked(api.nodes).mockResolvedValue({ nodes: SOURCES.nodes });
    vi.mocked(api.analytics).mockResolvedValue({ nodes: SOURCES.analytics });
    vi.mocked(api.adminFleetPerformance).mockResolvedValue({ nodes: SOURCES.performance! });
    vi.mocked(api.adminFleetData).mockResolvedValue(SOURCES.notes);
    vi.mocked(api.adminFleetIssues).mockResolvedValue({ issues: ISSUES });
    vi.mocked(api.adminFleetHistory).mockResolvedValue({ releases: [], days: [] });
    vi.mocked(api.adminFleetMender).mockResolvedValue({ total: 0, devices: [] });
    vi.mocked(api.adminUpdateFleetData).mockResolvedValue({ node_id: "ret1111", entry: {} });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  const open = async (listed = true) => {
    render(
      <MemoryRouter>
        <FleetDataPage />
      </MemoryRouter>,
    );
    if (listed) await screen.findByText("ret1111");
  };

  const bodyRows = () => screen.getAllByRole("row").filter((row) => within(row).queryAllByRole("cell").length > 0);

  it("shows how much of its radio's data a node processed, and a dash where that is not known", async () => {
    await open();
    const at = screen.getAllByRole("columnheader").findIndex((th) => th.textContent?.startsWith("Radio data processed"));
    const groups = screen.getAllByRole("row")[0]!.children.length;
    const shown = (id: string) => screen.getByText(id).closest("tr")!.children[at - groups]!.textContent;
    expect([shown("ret1111"), shown("ret2222")]).toEqual(["9.8%", "—"]);
  });

  it("marks a value with where it came from, and explains the dots under the column's ?", async () => {
    vi.mocked(api.adminFleetMender).mockResolvedValue({ total: 1, devices: [mender("ret1111")] });
    await open();
    const row = screen.getByText("ret1111").closest("tr")!;
    const version = within(row).getByText("v0.20.0");
    const dot = version.parentElement!.querySelector(".fleet-data-source-dot")!;
    expect(dot.getAttribute("data-from")).toBe("mender");
    expect(dot.getAttribute("title")).toBe("From Mender.");
    expect(within(row).getByText("success, 2026-11-29")).toBeTruthy();
    expect(within(row).getByText("60 s", { exact: false }).closest("td")!.textContent).toBe("60 s10 min");
    // A cell with a value is not greyed as one still waiting on Mender is.
    expect(version.closest("td")!.hasAttribute("data-source")).toBe(false);
    const quiet = screen.getByText("ret2222").closest("tr")!;
    expect(quiet.querySelectorAll("td[data-source='mender']").length).toBeGreaterThan(0);
    fireEvent.mouseEnter(screen.getByRole("button", { name: "About OS Version" }));
    const about = screen.getByRole("tooltip").textContent;
    expect(about).toContain("Green dotFrom Mender: its reading is the newer, or the node has not said.");
    expect(about).toContain("Yellow dotFrom the node itself: its reading is the newer, or Mender has nothing for this node.");
    expect(about).toContain("Orange dotMender's details for the node are out of date.");
  });

  it("shows the newer reading with its own dot, and the other one in the hover text, with no alarm", async () => {
    vi.mocked(api.adminFleetMender).mockResolvedValue({ total: 1, devices: [mender("ret1111")] });
    vi.mocked(api.adminNodeReports).mockResolvedValue([
      {
        ...SOURCES.reports![0]!,
        received_at: new Date((now - 60) * 1000).toISOString(),
        versions: { owl_os: "v0.21.0", retina_node: "" },
      },
    ]);
    await open();
    const row = screen.getByText("ret1111").closest("tr")!;
    const os = within(row).getByText("v0.21.0").parentElement!.querySelector(".fleet-data-source-dot")!;
    expect(os.getAttribute("data-from")).toBe("node");
    expect(os.getAttribute("title")).toBe("From the node itself. Mender says v0.20.0.");
    // The node did not give a retina-node release, so Mender's is shown.
    const stack = within(row).getByText("retina-node-v0.4.9.0").parentElement!.querySelector(".fleet-data-source-dot")!;
    expect(stack.getAttribute("title")).toBe("From Mender.");
    expect(document.querySelector(".fleet-data-source-dot[data-from='differs']")).toBeNull();
  });

  it("turns the dots orange once Mender's details are out of date, and yellow where Mender has nothing", async () => {
    const old = new Date((now - MENDER_FRESH_S - 60) * 1000).toISOString();
    vi.mocked(api.adminFleetMender).mockResolvedValue({ total: 1, devices: [mender("ret1111", { reported_at: old })] });
    const heard = new Date((now - 60) * 1000).toISOString();
    vi.mocked(api.adminNodeReports).mockResolvedValue([
      { ...SOURCES.reports![0]!, received_at: heard, versions: { owl_os: "v0.21.0", retina_node: "" } },
      { ...SOURCES.reports![0]!, node_id: "ret2222", received_at: heard, versions: { owl_os: "v0.18.0", retina_node: "" } },
    ]);
    await open();
    const dotOf = (shown: string) =>
      screen.getByText(shown).parentElement!.querySelector(".fleet-data-source-dot")!;
    // The node's word, shown because Mender's is out of date: orange.
    expect(dotOf("v0.21.0").getAttribute("data-from")).toBe("node-stale");
    expect(dotOf("v0.21.0").getAttribute("title")).toBe(
      "Mender's details for this node are out of date. This is from the node itself. Mender says v0.20.0.",
    );
    // Mender's old word, where the node has not said: orange too.
    expect(dotOf("retina-node-v0.4.9.0").getAttribute("data-from")).toBe("stale");
    // A node Mender has nothing on at all: yellow.
    expect(dotOf("v0.18.0").getAttribute("data-from")).toBe("node");
  });

  it("greys a Mender cell only when it has nothing to show, whichever of its fields that is", async () => {
    // Each of these two cells draws from more than one field, and sorts by one.
    vi.mocked(api.adminFleetMender).mockResolvedValue({
      total: 2,
      devices: [
        // An inventory interval and no update interval; an update with a result and no artifact or date.
        mender("ret1111", {
          update_poll_s: null,
          last_deployment_artifact: null,
          last_deployment_at: null,
          last_deployment_status: "failure",
        }),
        // Neither interval, and no update at all.
        mender("ret2222", {
          update_poll_s: null,
          inventory_poll_s: null,
          last_deployment_artifact: null,
          last_deployment_at: null,
          last_deployment_status: null,
        }),
      ],
    });
    await open();
    const cell = (node: string, shown: string) =>
      within(screen.getByText(node).closest("tr")!).getByText(shown, { exact: false }).closest("td")!;
    expect(cell("ret1111", "10 min").hasAttribute("data-source")).toBe(false);
    expect(cell("ret1111", "failure").hasAttribute("data-source")).toBe(false);
    const empty = screen.getByText("ret2222").closest("tr")!;
    const headers = [...document.querySelectorAll("thead tr:last-child th")].map((th) => th.textContent ?? "");
    for (const name of ["Last Update", "Mender Polling"]) {
      const td = empty.children[headers.findIndex((h) => h.includes(name))]!;
      expect(td.getAttribute("data-source")).toBe("mender");
    }
  });

  it("explains only the dots a column can show", async () => {
    await open();
    fireEvent.mouseEnter(screen.getByRole("button", { name: /^About Last Update/ }));
    const about = screen.getByRole("tooltip").textContent;
    expect(about).toContain("Green dot");
    expect(about).toContain("Orange dot");
    expect(about).not.toContain("Yellow dot");
  });

  it("reads Mender's devices a page at a time until it has them all", async () => {
    vi.mocked(api.adminFleetMender)
      .mockResolvedValueOnce({ total: 3, devices: [mender("ret1111"), mender("ret2222")] })
      .mockResolvedValueOnce({ total: 3, devices: [mender("ret3333")] });
    const sources = await loadFleetData({ mender: true });
    expect(sources.mender!.map((d) => d.node_id)).toEqual(["ret1111", "ret2222", "ret3333"]);
    expect(vi.mocked(api.adminFleetMender).mock.calls).toEqual([[0], [2]]);
  });

  it("shows the page without Mender's details when they cannot be read", async () => {
    vi.mocked(api.adminFleetMender).mockRejectedValue(new Error("no"));
    await open();
    expect(bodyRows()).toHaveLength(2);
    expect(await screen.findByText(/Mender's details/)).toBeTruthy();
  });

  it("lists every node under the workbook's column groups", async () => {
    await open();
    expect(bodyRows()).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Retired nodes" }));
    expect(bodyRows()).toHaveLength(3);
    for (const group of ["System", "Connectivity", "Issues", "Node Settings", "Tracker", "Software", "Location"]) {
      expect(screen.getByRole("columnheader", { name: group })).toBeTruthy();
    }
    expect(screen.getByText("WGBY-TV")).toBeTruthy();
  });

  it("only reads until something is saved: one request per source, and no write", async () => {
    await open();
    const { adminUpdateFleetData, ...reads } = api;
    for (const call of Object.values(reads)) expect(vi.mocked(call)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(adminUpdateFleetData)).not.toHaveBeenCalled();
  });

  it("shows the names, owners and types kept by hand", async () => {
    await open();
    const row = screen.getByText("ret1111").closest("tr")!;
    expect(within(row).getByText("Birchwood B")).toBeTruthy();
    expect(within(row).getByText("Ada")).toBeTruthy();
    expect(within(row).getByText("Field Test")).toBeTruthy();
    expect(screen.getByText("1 / 1")).toBeTruthy();
  });

  it("opens a node's errors from their count, newest first, and saves them as text", async () => {
    await open();
    const row = screen.getByText("ret1111").closest("tr")!;
    fireEvent.mouseEnter(within(row).getByRole("button", { name: /1 errors on ret1111/ }));
    const list = within(screen.getByRole("dialog", { name: /Errors on ret1111/ }));
    expect(list.getByText("POST unreachable")).toBeTruthy();
    expect(list.getByRole("button", { name: "Save .txt" })).toBeTruthy();
  });

  it("writes the errors out a line each, the time first", () => {
    const rows = buildRows(SOURCES, now);
    const text = errorsText(rows[0]!, new Date("2026-12-08T14:00:00Z"));
    expect(text.split("\n")[0]).toBe("Errors in the last 24 hours: ret1111 (Ada, Birchwood B)");
    expect(text).toContain("Saved 2026-12-08T14:00:00.000Z");
    expect(text).toContain(`${rows[0]!.errors[0]!.at}\tPOST unreachable`);
  });

  it("explains the summary's counts from the ? in its corner", async () => {
    await open();
    fireEvent.mouseEnter(screen.getByRole("button", { name: "About Fleet summary" }));
    const tip = within(screen.getByRole("tooltip"));
    expect(tip.getByText("Every system in service. Retired ones are left out.")).toBeTruthy();
    expect(tip.getByText("Every node on the radar server's list, retired ones included.")).toBeTruthy();
  });

  it("totals the server's list, and Mender's once there is a snapshot of it", async () => {
    await open();
    const total = (label: string) => screen.getByText(label).closest("div")!.querySelector("dd")!.textContent;
    expect(total("Server total")).toBe(String(FLEET.counts.both + FLEET.counts.registry_only));
    expect(total("Mender total")).toBe(
      FLEET.mirror.last_snapshot_at == null ? "\u2014" : String(FLEET.counts.both + FLEET.counts.mender_only),
    );
  });

  it("shows each node's open issues as a count a severity, and its worst", async () => {
    await open();
    const link = screen.getByRole("link", { name: "Open issues for ret1111: 1 Medium, 2 Low" });
    expect(link.getAttribute("href")).toBe("/fleet-issues?node=ret1111");
    expect(Array.from(link.querySelectorAll("[data-severity]"), (chip) => chip.getAttribute("data-severity"))).toEqual(["Medium", "Low"]);
    const row = screen.getByText("ret1111").closest("tr")!;
    expect(within(row).getByText("Medium").getAttribute("data-severity")).toBe("Medium");
  });

  it("opens on the one system a link asks for, a retired one included", async () => {
    render(
      <MemoryRouter initialEntries={["/fleet-data?q=ret3333"]}>
        <FleetDataPage />
      </MemoryRouter>,
    );
    expect(await screen.findByText("ret3333")).toBeTruthy();
    expect((screen.getByLabelText("Search the fleet data") as HTMLInputElement).value).toBe("ret3333");
    expect(bodyRows()).toHaveLength(1);
    // Clearing the search gives the fleet back, without the retired node.
    fireEvent.change(screen.getByLabelText("Search the fleet data"), { target: { value: "" } });
    expect(screen.queryByText("ret3333")).toBeNull();
    expect(screen.getByText("ret1111")).toBeTruthy();
  });

  it("does not show a retired node for its id typed into the search", async () => {
    await open();
    fireEvent.change(screen.getByLabelText("Search the fleet data"), { target: { value: "ret3333" } });
    expect(screen.queryByText("ret3333")).toBeNull();
    expect(screen.getByText("No nodes match")).toBeTruthy();
  });

  it("colours a Mender status by how expected it is", async () => {
    vi.mocked(api.adminFleetMender).mockResolvedValue({ total: 1, devices: [mender("ret1111")] });
    await open();
    const toned = Array.from(document.querySelectorAll(".fleet-data-mender"), (el) => [
      el.textContent,
      el.getAttribute("data-tone"),
    ]);
    expect(toned.length).toBeGreaterThan(0);
    for (const [status, tone] of toned) expect(tone).toBe(menderTone(status, false));
  });

  it("filters by type, and finds the nodes with none", async () => {
    await open();
    fireEvent.change(screen.getByLabelText("Filter by type"), { target: { value: "Lab" } });
    expect(bodyRows()).toHaveLength(1);
    expect(screen.getByText("ret2222")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retired nodes" }));
    fireEvent.change(screen.getByLabelText("Filter by type"), { target: { value: "none" } });
    expect(bodyRows()).toHaveLength(1);
    expect(screen.getByText("ret3333")).toBeTruthy();
  });

  it("saves an edit to that node alone, then reads the fleet again", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Edit Birchwood B" }));
    const dialog = screen.getByRole("dialog");
    expect((within(dialog).getByLabelText("Owner") as HTMLInputElement).value).toBe("Ada");
    fireEvent.change(within(dialog).getByLabelText("System name"), { target: { value: "Birchwood C" } });
    fireEvent.change(within(dialog).getByLabelText("Type"), { target: { value: "Customer" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await vi.waitFor(() => expect(vi.mocked(api.adminFleet)).toHaveBeenCalledTimes(2));
    // Only what was changed: the rest is left as the server has it now.
    expect(vi.mocked(api.adminUpdateFleetData)).toHaveBeenCalledExactlyOnceWith("ret1111", {
      system_name: "Birchwood C",
      type: "Customer",
    });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("sends a field cleared, and one put back as it was not at all", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Edit Birchwood B" }));
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("City"), { target: { value: "" } });
    fireEvent.change(within(dialog).getByLabelText("Owner"), { target: { value: "Grace" } });
    fireEvent.change(within(dialog).getByLabelText("Owner"), { target: { value: "Ada" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await vi.waitFor(() => expect(vi.mocked(api.adminUpdateFleetData)).toHaveBeenCalledExactlyOnceWith("ret1111", { city: "" }));
  });

  it("saves nothing and closes when nothing was changed", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Edit Birchwood B" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Save" }));

    await vi.waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(api.adminUpdateFleetData)).not.toHaveBeenCalled();
    expect(vi.mocked(api.adminFleet)).toHaveBeenCalledTimes(1);
  });

  it("keeps the form open and says why when a save is refused", async () => {
    vi.mocked(api.adminUpdateFleetData).mockRejectedValue(new Error("type must be one of Field Test, Customer, Lab, TBD"));
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Edit Birchwood B" }));
    fireEvent.change(within(screen.getByRole("dialog")).getByLabelText("Owner"), { target: { value: "Grace" } });
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Save" }));

    expect((await within(screen.getByRole("dialog")).findByRole("alert")).textContent).toContain("Not saved: type must be");
  });

  it("marks an error count the server could not hold all of as a least", async () => {
    const recent = new Date(Date.now() - 60_000).toISOString();
    const errors = Array.from({ length: 64 }, () => ({ at: recent, message: "x" }));
    vi.mocked(api.adminNodeReports).mockResolvedValue([{ ...SOURCES.reports![0]!, errors }]);
    await open();
    expect(screen.getByRole("button", { name: /^64 errors on ret1111/ }).textContent).toBe("64+");
  });

  it("puts what the Excel file covers right beside its button", async () => {
    await open();
    const button = screen.getByRole("button", { name: "Download Excel" });
    expect(button.nextElementSibling).toBe(screen.getByLabelText("What the Excel file covers"));
  });

  describe("retiring a node", () => {
    const retire = async () => {
      await open();
      fireEvent.click(screen.getByRole("button", { name: "Edit Birchwood B" }));
      const dialog = screen.getByRole("dialog");
      fireEvent.click(within(dialog).getByRole("button", { name: "Retire node" }));
      return dialog;
    };

    it("gives it the type Retired and nothing else, then reads the fleet again", async () => {
      vi.mocked(api.adminUpdateFleetData).mockResolvedValue({});
      await retire();

      await vi.waitFor(() => expect(vi.mocked(api.adminFleet)).toHaveBeenCalledTimes(2));
      expect(vi.mocked(api.adminUpdateFleetData)).toHaveBeenCalledExactlyOnceWith("ret1111", { type: "Retired" });
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("says why when it is not saved", async () => {
      vi.mocked(api.adminUpdateFleetData).mockRejectedValue(new Error("type must be one of"));
      const dialog = await retire();
      expect((await within(dialog).findByRole("alert")).textContent).toContain("Not retired: type must be one of");
    });
  });

  describe("a retired node", () => {
    beforeEach(() => {
      vi.mocked(api.adminFleetData).mockResolvedValue({
        ...SOURCES.notes!,
        nodes: { ...SOURCES.notes!.nodes, ret1111: { ...SOURCES.notes!.nodes.ret1111, type: "Retired" } },
      });
    });

    it("is left out of the list and the counts until asked for", async () => {
      await open(false);
      await screen.findByRole("button", { name: "Retired nodes" });
      expect(screen.queryByText("Birchwood B")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Retired nodes" }));
      expect(screen.getByText("Birchwood B")).toBeTruthy();
    });

    it("is offered no second retirement", async () => {
      await open(false);
      fireEvent.click(await screen.findByRole("button", { name: "Retired nodes" }));
      fireEvent.click(screen.getByRole("button", { name: "Edit Birchwood B" }));
      const dialog = screen.getByRole("dialog");
      expect(within(dialog).queryByRole("button", { name: "Retire node" })).toBeNull();
      expect(within(dialog).getByText(/Give it another type/)).toBeTruthy();
    });
  });

  it("downloads the rows on screen as an Excel file", async () => {
    const blobs: Blob[] = [];
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: (b: Blob) => (blobs.push(b), "blob:x"), revokeObjectURL: () => {} }));
    const clicked: string[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      clicked.push(this.download);
    });
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Download Excel" }));

    expect(clicked).toEqual(["fleet_data_2026-12-07_1200.xlsx"]);
    expect(blobs[0]!.type).toBe("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet");
    expect(blobs[0]!.size).toBeGreaterThan(1000);
    click.mockRestore();
  });

  it("offers no Edit when the hand-kept details could not be read", async () => {
    vi.mocked(api.adminFleetData).mockRejectedValue(new Error("boom"));
    await open();
    expect(screen.queryByRole("button", { name: /^Edit / })).toBeNull();
    expect(screen.getByRole("alert").textContent).toContain("the hand-kept details");
  });

  it("hides a group's columns when its switch is turned off", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Location" }));
    expect(screen.queryByRole("columnheader", { name: /Latitude/ })).toBeNull();
    expect(screen.queryByRole("columnheader", { name: "Location" })).toBeNull();
  });

  it("keeps the node and its owner when their own group is turned off", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "System" }));
    expect(screen.queryByRole("columnheader", { name: /Contact/ })).toBeNull();
    expect(screen.getByRole("columnheader", { name: /Owner\s*System Name/ })).toBeTruthy();
    expect(screen.getByText("ret1111")).toBeTruthy();
    expect(screen.getByText("Birchwood B")).toBeTruthy();
  });

  it("sets the claiming account under the contact, in one cell", async () => {
    await open();
    const cell = screen.getByText("N/A").closest("td")!;
    expect(within(cell).getByText("ada@example.com")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: /Contact Email\/Discord\s*Account/ })).toBeTruthy();
    expect(screen.queryByRole("columnheader", { name: /^Account/ })).toBeNull();
  });

  it("puts the Edit column under the first group, with no header cell of its own", async () => {
    await open();
    const system = screen.getByRole("columnheader", { name: "System" }) as HTMLTableCellElement;
    // Edit, the node, owner and name, contact and account, type.
    expect(system.colSpan).toBe(5);
    expect(system.parentElement!.firstElementChild).toBe(system);
  });

  it("puts the connectivity columns in the order they are read", async () => {
    await open();
    const names = screen.getAllByRole("columnheader").map((th) => th.textContent ?? "");
    const at = (label: string) => names.findIndex((name) => name.startsWith(label));
    const order = ["Mender Status", "Server Status", "Cloudflare Status", "Node State", "First Online"].map(at);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(order.every((i) => i >= 0)).toBe(true);
  });

  it("colours what a node says it is doing", async () => {
    await open();
    expect(screen.getByText("streaming").className).toBe("badge online");
  });

  describe("the units switch", () => {
    afterEach(() => window.localStorage.clear());

    it("starts in miles and feet, as the workbook reads", async () => {
      await open();
      expect(screen.getByRole("button", { name: "Imperial" }).getAttribute("aria-pressed")).toBe("true");
      expect(screen.getByRole("columnheader", { name: /^Altitude \(ft\)/ })).toBeTruthy();
      // 318.2 ft, 50.1 °C.
      const row = screen.getByText("ret1111").closest("tr")!;
      expect(within(row).getByText("318")).toBeTruthy();
      expect(within(row).getByText("122")).toBeTruthy();
    });

    it("turns the areas, heights and temperatures metric, and remembers it", async () => {
      await open();
      fireEvent.click(screen.getByRole("button", { name: "Metric" }));
      expect(screen.getByRole("columnheader", { name: /^Altitude \(m\)/ })).toBeTruthy();
      expect(screen.getByRole("columnheader", { name: /^Coverage Seen \(all time, km²\)/ })).toBeTruthy();
      const row = screen.getByText("ret1111").closest("tr")!;
      expect(within(row).getByText("97")).toBeTruthy();
      expect(within(row).getByText("50")).toBeTruthy();
      expect(window.localStorage.getItem("fleet-data-units")).toBe("metric");
    });
  });

  it("sets the last 24 hours of tracker figures first, then the daily averages, then the totals", async () => {
    await open();
    const names = screen.getAllByRole("columnheader").map((th) => th.textContent ?? "");
    const at = (label: string) => names.findIndex((name) => name.startsWith(label));
    const order = ["Tracks (24 h)", "Detections (24 h)", "Coverage (24 h", "Furthest Track (24 h", "Furthest Detection (24 h", "Tracks / Day", "Detections / Day", "Tracks (all time)", "Detections (all time)", "Coverage Seen (all time"].map(at);
    expect(order.every((i) => i >= 0)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
  });

  describe("a column's explanation", () => {
    it("opens from the ? beside its name and says what each state means", async () => {
      await open();
      const help = screen.getByRole("button", { name: "About Node State" });
      expect(screen.queryByRole("tooltip")).toBeNull();
      fireEvent.mouseEnter(help);
      const panel = screen.getByRole("tooltip");
      for (const state of ["starting", "streaming", "stalled", "paused", "error", "stopping"]) {
        expect(within(panel).getByText(state)).toBeTruthy();
      }
      fireEvent.mouseLeave(help);
      expect(screen.queryByRole("tooltip")).toBeNull();
    });

    it("opens on focus too, and closes on Escape", async () => {
      await open();
      const help = screen.getByRole("button", { name: "About Server Status" });
      fireEvent.focus(help);
      expect(within(screen.getByRole("tooltip")).getByText("Offline")).toBeTruthy();
      fireEvent.keyDown(help, { key: "Escape" });
      expect(screen.queryByRole("tooltip")).toBeNull();
    });

    it("says where a column that is not the server's comes from", async () => {
      await open();
      fireEvent.mouseEnter(screen.getByRole("button", { name: "About Mender Status" }));
      expect(screen.getByRole("tooltip").textContent).toContain("Blank until Mender's details reach the server");
      fireEvent.mouseLeave(screen.getByRole("button", { name: "About Mender Status" }));
      fireEvent.mouseEnter(screen.getByRole("button", { name: "About Owner / System Name" }));
      expect(screen.getByRole("tooltip").textContent).toContain("Kept by hand");
    });

    it("is there for every column", async () => {
      await open();
      const headers = screen.getAllByRole("columnheader").filter((th) => within(th).queryByRole("button", { name: /^About / }));
      // Every column header but the Edit column's and the seven group names.
      expect(headers).toHaveLength(screen.getAllByRole("columnheader").length - 8);
    });
  });

  it("sets the system's name under its owner, in one cell", async () => {
    await open();
    const cell = screen.getByText("Birchwood B").closest("td")!;
    expect(within(cell).getByText("Ada")).toBeTruthy();
    expect(screen.queryByRole("columnheader", { name: /^System Name/ })).toBeNull();
  });

  it("filters by server status and by search", async () => {
    await open();
    fireEvent.change(screen.getByLabelText("Filter by server status"), { target: { value: "Offline" } });
    expect(bodyRows()).toHaveLength(1);
    expect(screen.getByText("ret2222")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Filter by server status"), { target: { value: "all" } });
    fireEvent.change(screen.getByLabelText("Search the fleet data"), { target: { value: "ada@" } });
    expect(bodyRows()).toHaveLength(1);
  });

  it("sorts on a header, unknown values last both ways", async () => {
    await open();
    const ids = () => bodyRows().map((row) => within(row).getAllByRole("cell")[1]!.textContent!.slice(0, 7));
    const header = screen.getByRole("button", { name: /^Tracks \(all time\)/ });
    fireEvent.click(header);
    expect(ids()[0]).toBe("ret1111");
    fireEvent.click(header);
    expect(ids()[0]).toBe("ret1111");
  });

  it("carries on with blank columns when a source other than the fleet fails", async () => {
    vi.mocked(api.analytics).mockRejectedValue(new Error("boom"));
    await open();
    expect(screen.getByRole("alert").textContent).toContain("Could not load analytics");
    expect(bodyRows()).toHaveLength(2);
  });

  it("says so, and shows no table, when the fleet itself cannot be read", async () => {
    vi.mocked(api.adminFleet).mockRejectedValue(new Error("down"));
    render(
      <MemoryRouter>
        <FleetDataPage />
      </MemoryRouter>,
    );
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load the fleet");
    expect(screen.queryByRole("table")).toBeNull();
  });
});
