import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({
  api: {
    adminFleet: vi.fn(),
    adminNodeReports: vi.fn(),
    nodes: vi.fn(),
    analytics: vi.fn(),
    adminFleetPerformance: vi.fn(),
    adminFleetData: vi.fn(),
    adminFleetHistory: vi.fn(),
    adminFleetIssues: vi.fn(),
    adminRecordFleetHistory: vi.fn(),
  },
}));

import { api } from "../api/client";
import { KEPT_MS, forgetKept } from "../pages/admin/fleetData/kept";
import FleetAnalyticsPage from "../pages/admin/FleetAnalyticsPage";
import {
  FIGURES,
  byBroughtOnline,
  everyDay,
  latest,
  scatter,
  timeSeries,
  uptimeGrid,
  type FleetHistory,
} from "../pages/admin/fleetAnalytics/history";
import { buildRows, type FleetDataSources } from "../pages/admin/fleetData/fleetData";
import { consoleRoutes } from "../routes";
import type { AdminFleet, AdminFleetRow } from "../types";

const NOW = new Date("2026-12-07T12:00:00Z");
const now = NOW.getTime() / 1000;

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
  counts: { both: 0, registry_only: 2, mender_only: 0 },
  rows: [
    { ...BLANK, node_id: "ret1111", node_ref: "nde1111", first_seen_at: now - 100 * 86_400, last_seen_at: now - 30 },
    { ...BLANK, node_id: "ret2222", node_ref: "nde2222", first_seen_at: now - 10 * 86_400, last_seen_at: now - 40 },
  ],
};

const SOURCES: FleetDataSources = {
  fleet: FLEET,
  reports: [],
  nodes: {},
  analytics: {
    nde1111: { metrics: { total_tracks: 1000, avg_snr: 8 } },
    nde2222: { metrics: { total_tracks: 300, avg_snr: 6 } },
  },
  performance: [],
  notes: {
    nodes: { ret1111: { system_name: "Birchwood B", owner: "Ada", type: "Field Test" }, ret2222: { type: "Lab" } },
    types: ["Field Test", "Customer", "Lab", "External", "TBD"],
  },
  failed: [],
};

const HISTORY: FleetHistory = {
  releases: [{ date: "2026-12-02", label: "OS 20" }],
  days: [
    { date: "2026-12-01", nodes: { ret1111: { state: "ok", tracks_4h: 400 }, ret2222: { state: "down" } } },
    { date: "2026-12-02", nodes: { ret1111: { state: "issue" } } },
    { date: "2026-12-03", nodes: { ret1111: { state: "ok", tracks_4h: 500 }, ret2222: { state: "ok", tracks_4h: 100 } } },
  ],
};

// Each test opens its page as for the first time.
beforeEach(() => forgetKept());

describe("the uptime grid", () => {
  const grid = uptimeGrid(HISTORY, ["ret1111", "ret2222"], 0);

  it("has a column a day and a row a node, in the order given", () => {
    expect(grid.dates).toEqual(["2026-12-01", "2026-12-02", "2026-12-03"]);
    expect(grid.rows.map((r) => r.nodeId)).toEqual(["ret1111", "ret2222"]);
    expect(grid.rows[0]!.cells).toEqual(["ok", "issue", "ok"]);
  });

  it("leaves a day nothing was recorded for a node empty, and out of its share", () => {
    expect(grid.rows[1]!.cells).toEqual(["down", null, "ok"]);
    expect(grid.rows[1]!.up).toBe(50);
  });

  it("counts a day with an issue open as up", () => {
    expect(grid.rows[0]!.up).toBe(100);
  });

  it("marks a release on its day", () => {
    expect(grid.releases).toEqual([null, "OS 20", null]);
  });

  it("keeps to the last days asked for", () => {
    expect(uptimeGrid(HISTORY, ["ret1111"], 2).dates).toEqual(["2026-12-02", "2026-12-03"]);
  });

  describe("a day nothing at all was recorded on", () => {
    const gapped: FleetHistory = {
      releases: [],
      days: [
        { date: "2026-12-07", nodes: { ret1111: { state: "ok" } } },
        { date: "2026-12-10", nodes: { ret1111: { state: "ok" } } },
      ],
    };

    it("still has its column", () => {
      expect(everyDay(gapped.days).map((d) => d.date)).toEqual(["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]);
      expect(uptimeGrid(gapped, ["ret1111"], 0).dates).toHaveLength(4);
    });

    it("reads as no data for a node in service, and is left out of its share", () => {
      const at = (date: string) => Date.parse(`${date}T12:00:00Z`) / 1000;
      const heard = new Map([["ret1111", { lastSeen: at("2026-12-10"), online: at("2026-12-01"), retired: false }]]);
      const row = uptimeGrid(gapped, ["ret1111"], 0, heard).rows[0]!;
      expect(row.cells).toEqual(["ok", "unknown", "unknown", "ok"]);
      expect(row.up).toBe(100);
    });

    it("leaves days already in order alone, and counts the window in calendar days", () => {
      expect(everyDay(HISTORY.days)).toEqual(HISTORY.days);
      expect(uptimeGrid(gapped, ["ret1111"], 2).dates).toEqual(["2026-12-09", "2026-12-10"]);
    });
  });

  describe("a day the node was offline as expected", () => {
    const history: FleetHistory = {
      releases: [],
      days: [
        { date: "2026-12-01", nodes: { ret1111: { state: "ok" } } },
        { date: "2026-12-02", nodes: { ret1111: { state: "expected", note: "waiting on an antenna" } } },
        { date: "2026-12-03", nodes: { ret1111: { state: "down" } } },
        { date: "2026-12-04", nodes: { ret1111: { state: "expected" } } },
        { date: "2026-12-05", nodes: {} },
      ],
    };

    it("is its own state, and is left out of the share: neither up nor an outage", () => {
      const row = uptimeGrid(history, ["ret1111"], 0).rows[0]!;
      expect(row.cells.slice(0, 4)).toEqual(["ok", "expected", "down", "expected"]);
      // One day up of the two that count.
      expect(row.up).toBe(50);
    });

    it("carries on as expected through days not recorded, once the node has gone quiet", () => {
      const heard = new Map([["ret1111", { lastSeen: Date.parse("2026-12-04T10:00:00Z") / 1000, retired: false }]]);
      const row = uptimeGrid(history, ["ret1111"], 0, heard).rows[0]!;
      expect(row.cells[4]).toBe("expected");
      expect(row.inferred[4]).toBe(true);
    });

    it("has no share when every day that was recorded was expected", () => {
      const only: FleetHistory = { releases: [], days: [{ date: "2026-12-01", nodes: { ret1111: { state: "expected" } } }] };
      expect(uptimeGrid(only, ["ret1111"], 0).rows[0]!.up).toBeNull();
    });
  });

  describe("a day nothing was recorded for", () => {
    const day = (date: string) => Date.parse(`${date}T00:00:00Z`) / 1000;
    const heard = (lastSeen: number | null, retired = false) => new Map([["ret9999", { lastSeen, retired }]]);

    it("is down once the node had already gone quiet", () => {
      // Last heard part way through the 1st: the 2nd and 3rd fall wholly after.
      const row = uptimeGrid(HISTORY, ["ret9999"], 0, heard(day("2026-12-01") + 3600)).rows[0]!;
      expect(row.cells).toEqual(["ok", "down", "down"]);
      expect(row.inferred).toEqual([false, true, true]);
      expect(row.seen).toEqual([true, false, false]);
      expect(row.up).toBe(33.3);
    });

    it("is up on the days the server first and last heard from the node", () => {
      const live = new Map([
        ["ret9999", { firstSeen: day("2026-12-01") + 60, lastSeen: day("2026-12-03") + 60, retired: false }],
      ]);
      const row = uptimeGrid(HISTORY, ["ret9999"], 0, live).rows[0]!;
      expect(row.cells).toEqual(["ok", null, "ok"]);
      expect(row.seen).toEqual([true, false, true]);
    });

    it("stays empty for a node still being heard from", () => {
      expect(uptimeGrid(HISTORY, ["ret9999"], 0, heard(day("2026-12-07"))).rows[0]!.cells).toEqual([null, null, null]);
    });

    it("stays empty for a node retired on purpose, and for one never heard from", () => {
      expect(uptimeGrid(HISTORY, ["ret9999"], 0, heard(day("2026-11-01"), true)).rows[0]!.cells).toEqual([null, null, null]);
      expect(uptimeGrid(HISTORY, ["ret9999"], 0, heard(null)).rows[0]!.cells).toEqual([null, null, null]);
    });

    it("is unknown from the day the node was brought online, and blank before it", () => {
      const live = new Map([["ret9999", { online: day("2026-12-02") + 60, lastSeen: day("2026-12-09"), retired: false }]]);
      const row = uptimeGrid(HISTORY, ["ret9999"], 0, live).rows[0]!;
      expect(row.cells).toEqual([null, "unknown", "unknown"]);
      expect(row.up).toBeNull();
    });

    it("is blank again once a retired node was last heard from", () => {
      const gone = new Map([["ret9999", { online: day("2026-12-01"), lastSeen: day("2026-12-01") + 60, retired: true }]]);
      expect(uptimeGrid(HISTORY, ["ret9999"], 0, gone).rows[0]!.cells).toEqual(["ok", null, null]);
    });

    it("reads a down or issue day as expected where it is accounted for, and leaves an up day alone", () => {
      const row = uptimeGrid(HISTORY, ["ret1111", "ret2222"], 0, new Map(), (id, date, recorded) =>
        recorded !== "ok" && (id === "ret2222" || date === "2026-12-02") ? "expected" : recorded,
      );
      expect(row.rows[0]!.cells).toEqual(["ok", "expected", "ok"]);
      expect(row.rows[1]!.cells).toEqual(["expected", null, "ok"]);
      expect(row.rows[1]!.up).toBe(100);
    });

    it("never writes over a day that was recorded", () => {
      const quiet = new Map([["ret1111", { lastSeen: day("2026-11-01"), retired: false }]]);
      const row = uptimeGrid(HISTORY, ["ret1111"], 0, quiet).rows[0]!;
      expect(row.cells).toEqual(["ok", "issue", "ok"]);
      expect(row.inferred).toEqual([false, false, false]);
    });
  });

  it("has no share for a node with nothing recorded", () => {
    expect(uptimeGrid(HISTORY, ["ret9999"], 0).rows[0]!.up).toBeNull();
  });
});

describe("the order of the uptime grid", () => {
  const rows = buildRows(SOURCES, now);

  it("puts the node longest in service first", () => {
    // ret1111 was first heard 100 days ago, ret2222 10.
    expect(byBroughtOnline([...rows].reverse(), null).map((r) => r.nodeId)).toEqual(["ret1111", "ret2222"]);
  });

  it("goes by the day on record where that is earlier than the server first heard it", () => {
    const history = { ...HISTORY, first_online: { ret2222: "2026-02-03" } };
    expect(byBroughtOnline(rows, history).map((r) => r.nodeId)).toEqual(["ret2222", "ret1111"]);
  });
});

describe("a figure over time", () => {
  it("has a point for each day a node had a value, a value a node", () => {
    expect(timeSeries(HISTORY, "tracks_4h", ["ret1111", "ret2222"])).toEqual([
      { date: "2026-12-01", ret1111: 400 },
      { date: "2026-12-03", ret1111: 500, ret2222: 100 },
    ]);
  });

  it("averages the nodes that had a value that day", () => {
    expect(timeSeries(HISTORY, "tracks_4h", ["ret1111", "ret2222"], true)).toEqual([
      { date: "2026-12-01", average: 400 },
      { date: "2026-12-03", average: 300 },
    ]);
  });

  it("is empty for a figure nothing recorded", () => {
    expect(timeSeries(HISTORY, "furthest_track_km", ["ret1111"])).toEqual([]);
  });
});

describe("one figure against another", () => {
  const rows = buildRows(SOURCES, now);
  const figure = (key: string) => FIGURES.find((f) => f.key === key)!;

  it("has a point for each node with both, named as the node is", () => {
    expect(scatter(rows, figure("avgSnr"), figure("tracks"))).toEqual([
      { nodeId: "ret1111", label: "Birchwood B", x: 8, y: 1000 },
      { nodeId: "ret2222", label: "ret2222", x: 6, y: 300 },
    ]);
  });

  it("takes a figure the rows do not hold from the last day it was recorded", () => {
    expect(latest(HISTORY, "tracks_4h")).toEqual(new Map([["ret1111", 500], ["ret2222", 100]]));
    expect(scatter(rows, figure("avgSnr"), figure("tracks_4h"), HISTORY).map((p) => p.y)).toEqual([500, 100]);
  });

  it("offers every figure, the rows' own and the recorded ones", () => {
    const keys = FIGURES.map((f) => f.key);
    expect(keys).toContain("avgSnr");
    expect(keys).toContain("tracks_4h");
    expect(new Set(keys).size).toBe(keys.length);
  });

  it("leaves out a node missing either", () => {
    expect(scatter(rows, figure("avgSnr"), figure("cpuPct"))).toEqual([]);
  });
});

describe("the Fleet Visualization page", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW });
    // Recharts sizes its charts with one; jsdom has none.
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    vi.mocked(api.adminFleet).mockResolvedValue(FLEET);
    vi.mocked(api.adminNodeReports).mockResolvedValue([]);
    vi.mocked(api.nodes).mockResolvedValue({ nodes: {} });
    vi.mocked(api.analytics).mockResolvedValue({ nodes: SOURCES.analytics });
    vi.mocked(api.adminFleetPerformance).mockResolvedValue({ nodes: [] });
    vi.mocked(api.adminFleetData).mockResolvedValue(SOURCES.notes);
    vi.mocked(api.adminFleetHistory).mockResolvedValue(HISTORY);
    vi.mocked(api.adminFleetIssues).mockResolvedValue({ issues: [] });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  const open = async () => {
    render(
      <MemoryRouter>
        <FleetAnalyticsPage />
      </MemoryRouter>,
    );
    await screen.findByRole("button", { name: "Uptime" });
    await screen.findByText("Ada");
  };

  it("opens on the graph the address asks for", async () => {
    const { unmount } = render(
      <MemoryRouter initialEntries={["/fleet-visualization?view=explorer&y=tracks_4h&node=ret2222"]}>
        <FleetAnalyticsPage />
      </MemoryRouter>,
    );
    expect(((await screen.findByLabelText("Y axis")) as HTMLSelectElement).value).toBe("tracks_4h");
    expect((screen.getByLabelText("Node") as HTMLSelectElement).value).toBe("ret2222");
    expect((screen.getByLabelText("X axis") as HTMLSelectElement).value).toBe("time");
    unmount();
  });

  it("on Refresh brings today up to date and reads everything again", async () => {
    vi.mocked(api.adminRecordFleetHistory).mockResolvedValue({ date: "2026-12-04", nodes: 2 });
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await vi.waitFor(() => expect(vi.mocked(api.adminFleetHistory)).toHaveBeenCalledTimes(2));
    expect(api.adminRecordFleetHistory).toHaveBeenCalledOnce();
    expect(vi.mocked(api.adminFleetIssues)).toHaveBeenCalledTimes(2);
  });

  it("still reads again when today could not be updated, and says why", async () => {
    vi.mocked(api.adminRecordFleetHistory).mockRejectedValue(new Error("The fleet history file is unreadable"));
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("Today not updated: The fleet history file is unreadable")).toBeTruthy();
    await vi.waitFor(() => expect(vi.mocked(api.adminFleetHistory)).toHaveBeenCalledTimes(2));
  });

  it("says beside Refresh when the newest day was last written", async () => {
    const history = await vi.mocked(api.adminFleetHistory)();
    const days = history.days.map((d, i) =>
      i === history.days.length - 1 ? { ...d, recorded_at: "2026-12-08T15:01:00+00:00" } : d,
    );
    vi.mocked(api.adminFleetHistory).mockResolvedValue({ ...history, days });
    await open();
    expect(screen.getByText("Updated 2026-12-08 15:01 UTC")).toBeTruthy();
  });

  it("opens the grid on its newest days, and rules off each month as it does a release", async () => {
    const width = vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockReturnValue(1800);
    await open();
    const table = screen.getByRole("table");
    expect((table.parentElement as HTMLElement).scrollLeft).toBe(1800);
    const months = Array.from(table.querySelectorAll("th.fleet-uptime-month"));
    expect(months.map((th) => [th.textContent, th.classList.contains("on")])).toEqual([
      ["Dec", true],
      ["", false],
      ["", false],
    ]);
    width.mockRestore();
  });

  it("says what clicking a day does, ahead of the legend's swatches", async () => {
    await open();
    const hint = screen.getByText("Click a day to see the issues that were open that day.");
    expect(hint.parentElement!.firstElementChild).toBe(hint);
  });

  it("has no way to import a history", async () => {
    await open();
    expect(screen.queryByRole("button", { name: /import/i })).toBeNull();
  });

  it("draws the daily record's figures against time", () => {
    const keys = FIGURES.map((f) => f.key);
    for (const key of ["tracks_day", "detections_day", "issues_medium", "availability24h", "radioShare24h", "tempC"]) {
      expect(keys).toContain(key);
    }
  });

  it("greys a day a known issue accounts for", async () => {
    vi.mocked(api.adminFleetIssues).mockResolvedValue({
      issues: [{ id: "a", node_id: "ret1111", issue: "Offline", severity: "Low", status: "Open", known: true, occurred: "2026-12-02", last_seen: "2026-12-02", follow_up: "moving house" }],
    });
    await open();
    const cell = screen.getByText("Ada").closest("tr")!.querySelector('td[title^="2026-12-02"]')!;
    expect(cell.className).toContain("expected");
    expect(cell.getAttribute("title")).toContain("moving house");
  });

  it("shows each node's type beside it on the grid", async () => {
    await open();
    expect(within(screen.getByText("Ada").closest("tr")!).getByText("Field Test")).toBeTruthy();
  });

  it("opens a day's issues for its node when the day is clicked", async () => {
    const Where = () => {
      const { pathname, search } = useLocation();
      return <p>{`at ${pathname}${search}`}</p>;
    };
    render(
      <MemoryRouter>
        <Routes>
          <Route path="/" element={<FleetAnalyticsPage />} />
          <Route path="/fleet-issues" element={<Where />} />
        </Routes>
      </MemoryRouter>,
    );
    const row = (await screen.findByText("Ada")).closest("tr")!;
    fireEvent.click(row.querySelector('td[title^="2026-12-02"]')!);
    expect(await screen.findByText("at /fleet-issues?node=ret1111&day=2026-12-02&status=all")).toBeTruthy();
  });

  it("is on the admin console alone", () => {
    const paths = (isAdmin: boolean) => consoleRoutes(isAdmin, { syntheticFleet: false }).map((r) => r.path);
    expect(paths(true)).toContain("/fleet-visualization");
    expect(paths(false)).not.toContain("/fleet-visualization");
  });

  it("is still reached by the address it had before it was renamed", () => {
    const old = consoleRoutes(true, { syntheticFleet: false }).find((r) => r.path === "/fleet-analytics");
    expect(old).toEqual({ path: "/fleet-analytics", to: "/fleet-visualization" });
  });

  it("opens on the uptime grid, a row a node and a cell a day", async () => {
    await open();
    const row = screen.getByText("Ada").closest("tr")!;
    expect(within(row).getByText("Birchwood B")).toBeTruthy();
    expect(within(row).getByText("100%")).toBeTruthy();
    expect(row.querySelectorAll("td.fleet-uptime-cell")).toHaveLength(3);
    // Recorded with an issue and no issue on file for it: Medium.
    expect(row.querySelector("td.fleet-uptime-cell.medium")!.getAttribute("title")).toBe(
      "2026-12-02: Online, Medium issue open",
    );
    expect(screen.getByText("OS 20")).toBeTruthy();
  });

  it("only reads until asked to refresh", async () => {
    await open();
    expect(vi.mocked(api.adminRecordFleetHistory)).not.toHaveBeenCalled();
  });

  describe("what it asks the server for", () => {
    const figures = [api.adminNodeReports, api.nodes, api.analytics, api.adminFleetPerformance];
    const grid = [api.adminFleet, api.adminFleetData, api.adminFleetHistory, api.adminFleetIssues];
    const asked = (calls: unknown[]) => calls.map((call) => vi.mocked(call as () => unknown).mock.calls.length);

    it("is only what the grid draws from, until the Explorer is opened", async () => {
      await open();
      expect(asked(grid)).toEqual([1, 1, 1, 1]);
      expect(asked(figures)).toEqual([0, 0, 0, 0]);
    });

    it("is the nodes' figures as well from the first time the Explorer is opened, and not again for the grid", async () => {
      await open();
      fireEvent.click(screen.getByRole("button", { name: "Explorer" }));
      await vi.waitFor(() => expect(asked(figures)).toEqual([1, 1, 1, 1]));
      fireEvent.click(screen.getByRole("button", { name: "Uptime" }));
      await screen.findByRole("table");
      expect(asked(figures)).toEqual([1, 1, 1, 1]);
      expect(asked(grid)).toEqual([2, 2, 2, 2]);
    });

    it("is everything at once when it opens on the Explorer", async () => {
      render(
        <MemoryRouter initialEntries={["/fleet-visualization?view=explorer"]}>
          <FleetAnalyticsPage />
        </MemoryRouter>,
      );
      await vi.waitFor(() => expect(asked(figures)).toEqual([1, 1, 1, 1]));
    });
  });

  describe("opened again", () => {
    it("shows what it showed last at once, and the fresh answer when it lands", async () => {
      await open();
      cleanup();
      // The second visit's requests are held: nothing fresh has landed.
      let land: (value: unknown) => void = () => {};
      vi.mocked(api.adminFleet).mockReturnValue(new Promise((resolve) => (land = resolve)) as never);
      render(
        <MemoryRouter>
          <FleetAnalyticsPage />
        </MemoryRouter>,
      );
      expect(screen.getByText("Ada")).toBeTruthy();
      expect(vi.mocked(api.adminFleet)).toHaveBeenCalledTimes(2);

      await act(async () => land({ ...FLEET, rows: FLEET.rows.slice(1) }));
      await vi.waitFor(() => expect(screen.queryByText("Ada")).toBeNull());
    });

    it("keeps what it showed last on screen, with the reason, when the fresh request fails", async () => {
      await open();
      cleanup();
      vi.mocked(api.adminFleet).mockRejectedValue(new Error("No response within 10000 ms"));
      render(
        <MemoryRouter>
          <FleetAnalyticsPage />
        </MemoryRouter>,
      );
      expect((await screen.findByRole("alert")).textContent).toContain("No response within 10000 ms");
      expect(screen.getByText("Ada")).toBeTruthy();
    });

    it("shows nothing kept once it is older than ten minutes", async () => {
      await open();
      cleanup();
      vi.setSystemTime(new Date(NOW.getTime() + KEPT_MS + 1000));
      vi.mocked(api.adminFleet).mockReturnValue(new Promise(() => {}) as never);
      render(
        <MemoryRouter>
          <FleetAnalyticsPage />
        </MemoryRouter>,
      );
      expect(screen.queryByText("Ada")).toBeNull();
    });
  });

  it("keeps to the nodes of the type chosen", async () => {
    await open();
    fireEvent.change(screen.getByLabelText("Filter by type"), { target: { value: "Lab" } });
    expect(screen.queryByText("Ada")).toBeNull();
    expect(screen.getAllByText("ret2222").length).toBeGreaterThan(0);
  });

  it("switches to the explorer, against time first", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Explorer" }));
    expect((screen.getByLabelText("X axis") as HTMLSelectElement).value).toBe("time");
    expect(screen.getByRole("img", { name: "Tracks (4 h) over time" })).toBeTruthy();
    expect(screen.getByText(/2 lines\./)).toBeTruthy();
  });

  it("draws one figure against another once the X axis is one", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Explorer" }));
    fireEvent.change(screen.getByLabelText("X axis"), { target: { value: "tracks" } });
    fireEvent.change(screen.getByLabelText("Y axis"), { target: { value: "avgSnr" } });
    // The nodes' figures are asked for when the Explorer is opened.
    expect(await screen.findByRole("img", { name: "Avg SNR (dB) against Tracks (all time)" })).toBeTruthy();
    expect(screen.getByText(/2 nodes, as the fleet stands now/)).toBeTruthy();
  });

  it("offers every figure on both axes, labelled X axis and Y axis", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Explorer" }));
    expect(screen.getByText("X axis")).toBeTruthy();
    expect(screen.getByText("Y axis")).toBeTruthy();
    const values = (label: string) => Array.from((screen.getByLabelText(label) as HTMLSelectElement).options, (o) => o.value);
    expect(values("Y axis")).toEqual(FIGURES.map((f) => f.key));
    expect(values("X axis")).toEqual(["time", ...FIGURES.map((f) => f.key)]);
  });

  it("says a live figure has no days recorded yet when drawn against time", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Explorer" }));
    fireEvent.change(screen.getByLabelText("Y axis"), { target: { value: "avgSnr" } });
    expect(screen.getByText(/Avg SNR \(dB\) is not recorded day by day yet/)).toBeTruthy();
  });

  it("lists the uptime grid with the node longest in service first, and says since when", async () => {
    await open();
    const names = Array.from(document.querySelectorAll(".fleet-uptime tbody th"), (th) => th.getAttribute("title"));
    expect(names).toEqual(["ret1111", "ret2222"]);
    expect(within(screen.getByText("Ada").closest("tr")!).getByTitle("Online since 2026-08-29")).toBeTruthy();
  });

  it("leaves retired nodes out until asked for them", async () => {
    vi.mocked(api.adminFleet).mockResolvedValue({
      ...FLEET,
      rows: [...FLEET.rows, { ...BLANK, node_id: "ret3333", node_ref: "nde3333", status: "retired" }],
    });
    await open();
    expect(screen.queryByTitle("ret3333")).toBeNull();
    expect(screen.getByText("2 nodes")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retired nodes" }));
    expect(screen.getByTitle("ret3333")).toBeTruthy();
    expect(screen.getByText("3 nodes")).toBeTruthy();
  });

  it("says why a node was expected to be offline when its day is hovered", async () => {
    vi.mocked(api.adminFleetHistory).mockResolvedValue({
      ...HISTORY,
      days: [...HISTORY.days, { date: "2026-12-04", nodes: { ret1111: { state: "expected", note: "waiting on an antenna" } } }],
    });
    await open();
    const cell = screen.getByText("Ada").closest("tr")!.querySelector("td.fleet-uptime-cell.expected")!;
    expect(cell.getAttribute("title")).toBe("2026-12-04: Known reason: waiting on an antenna");
  });

  it("says so when a figure was never recorded", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Explorer" }));
    fireEvent.change(screen.getByLabelText("Y axis"), { target: { value: "furthest_track_km" } });
    expect(screen.getByText(/No recorded days hold Furthest Track \(km\)/)).toBeTruthy();
  });

  it("carries on with the live figures when the history cannot be read", async () => {
    vi.mocked(api.adminFleetHistory).mockRejectedValue(new Error("boom"));
    render(
      <MemoryRouter>
        <FleetAnalyticsPage />
      </MemoryRouter>,
    );
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load the fleet");
    fireEvent.click(screen.getByRole("button", { name: "Explorer" }));
    fireEvent.change(screen.getByLabelText("X axis"), { target: { value: "tracks" } });
    fireEvent.change(screen.getByLabelText("Y axis"), { target: { value: "avgSnr" } });
    expect(await screen.findByText(/2 nodes, as the fleet stands now/)).toBeTruthy();
  });
});
