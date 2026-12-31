import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
    adminUpdateFleetIssue: vi.fn(),
    adminSyncFleetCheck: vi.fn(),
  },
}));

import { api } from "../api/client";
import { forgetKept } from "../pages/admin/fleetData/kept";
import FleetIssuesPage from "../pages/admin/FleetIssuesPage";
import {
  covers,
  dayState,
  figureFor,
  filterIssues,
  isOpen,
  graphLink,
  sortIssues,
  type FleetIssue,
  type IssueFilter,
} from "../pages/admin/fleetIssues/issues";
import { consoleRoutes } from "../routes";
import type { AdminFleet } from "../types";

const ISSUES: FleetIssue[] = [
  { id: "a", node_id: "ret1111", issue: "Offline", severity: "High", status: "Open", created: "2026-12-07", occurred: "2026-11-20", last_seen: "2026-12-07", follow_up: "antenna down, expected" },
  { id: "b", node_id: "ret1111", issue: "Offline", severity: "High", status: "Closed", created: "2026-11-05", occurred: "2026-11-05", closed_on: "2026-11-08", last_seen: "2026-11-07" },
  { id: "c", node_id: "ret1111", issue: "No name tag", severity: "Info", status: "Closed", created: "2026-11-01", occurred: "2026-11-01", closed_on: "2026-11-25", last_seen: "2026-11-18" },
  { id: "d", node_id: "ret2222", issue: "Tracker: no data", severity: "Medium", status: "Open", created: "2026-12-01", occurred: "2026-12-01", last_seen: "2026-12-07" },
];

const ANY: IssueFilter = { nodeId: null, day: null, status: "all", severity: null };
const ids = (filter: Partial<IssueFilter>) => filterIssues(ISSUES, { ...ANY, ...filter }).map((i) => i.id);

// Each test opens its page as for the first time.
beforeEach(() => forgetKept());

describe("an issue's days", () => {
  it("run from the day it occurred to the day it was closed", () => {
    expect(covers(ISSUES[2]!, "2026-10-31")).toBe(false);
    expect(covers(ISSUES[2]!, "2026-11-01")).toBe(true);
    expect(covers(ISSUES[2]!, "2026-11-25")).toBe(true);
    expect(covers(ISSUES[2]!, "2026-11-26")).toBe(false);
  });

  it("run on while it is open, past the day it was last seen", () => {
    expect(covers(ISSUES[0]!, "2026-12-07")).toBe(true);
    expect(covers(ISSUES[0]!, "2026-12-20")).toBe(true);
    expect(covers(ISSUES[0]!, "2026-11-19")).toBe(false);
  });

  it("run to the day it was last seen when it is not open and has no closing date", () => {
    const ended = { ...ISSUES[0]!, status: "Closed" };
    expect(covers(ended, "2026-12-07")).toBe(true);
    expect(covers(ended, "2026-12-08")).toBe(false);
  });
});

describe("filtering the issues", () => {
  it("lists them newest first, and keeps one status when asked", () => {
    expect(ids({})).toEqual(["a", "d", "b", "c"]);
    expect(ids({ status: "Open" })).toEqual(["a", "d"]);
    expect(ids({ status: "Closed" })).toEqual(["b", "c"]);
  });

  it("keeps one node's, and one severity's", () => {
    expect(ids({ nodeId: "ret2222" })).toEqual(["d"]);
    expect(ids({ severity: "info" })).toEqual(["c"]);
  });

  it("keeps the issues running on a day, the worst first", () => {
    expect(ids({ nodeId: "ret1111", day: "2026-11-22" })).toEqual(["a", "c"]);
    expect(ids({ nodeId: "ret1111", day: "2026-11-06" })).toEqual(["b", "c"]);
    expect(ids({ day: "2026-12-05" })).toEqual(["a", "d"]);
  });
});

describe("how a day reads against its issues", () => {
  const offline = ISSUES[0]!; // High, open on ret1111 from 2026-11-20
  const known = { ...offline, known: true };
  const tuning = { ...ISSUES[3]!, node_id: "ret1111", occurred: "2026-11-21", severity: "Low" };
  const at = (issues: FleetIssue[], recorded: "ok" | "issue" | "down", day = "2026-11-22") =>
    dayState(issues, "ret1111", day, recorded);

  it("takes the severity of the worst issue running on a day up, and none for an Info one", () => {
    expect(at([tuning], "ok")).toBe("low");
    expect(at([tuning, { ...tuning, id: "m", severity: "Medium" }], "ok")).toBe("medium");
    expect(at([tuning, { ...offline, issue: "Other" }], "ok")).toBe("high");
    expect(at([tuning, { ...offline, issue: "Other", known: true }], "ok")).toBe("low");
    expect(at([{ ...tuning, severity: "Info" }], "ok")).toBe("ok");
    expect(at([tuning], "ok", "2026-11-20")).toBe("ok");
  });

  it("is grey only once every issue of Low or above is marked known", () => {
    expect(at([{ ...tuning, known: true }], "ok")).toBe("expected");
    expect(at([{ ...tuning, known: true }, { ...tuning, id: "e", issue: "Other" }], "issue")).toBe("low");
  });

  it("leaves a day up as it is for an Info issue, marked known or not", () => {
    const info = { ...tuning, severity: "Info", known: true };
    expect(at([info], "ok")).toBe("ok");
    expect(at([info], "issue")).toBe("medium");
    expect(at([info, { ...tuning, id: "e", issue: "Other" }], "ok")).toBe("low");
  });

  it("reads a day recorded with an issue as medium when none covers it", () => {
    expect(at([], "issue")).toBe("medium");
  });

  it("is grey on a day down with a known issue, whatever it is called or rated", () => {
    expect(at([known], "down")).toBe("expected");
    expect(at([{ ...known, severity: "Info" }], "down")).toBe("expected");
    expect(at([{ ...known, issue: "Tracker: no tracks", severity: "Info" }], "down")).toBe("expected");
    expect(at([offline], "down")).toBe("down");
    expect(at([], "down")).toBe("down");
    // Not from before the marked issue began.
    expect(at([{ ...known, issue: "Tracker: no tracks", severity: "Info" }], "down", "2026-11-19")).toBe("down");
  });

  it("stays down while another issue of Low or above is not known", () => {
    expect(at([known, tuning], "down")).toBe("down");
    expect(at([known, { ...tuning, severity: "Info" }], "down")).toBe("expected");
  });
});

describe("an issue marked to follow up", () => {
  const marked: FleetIssue = { ...ISSUES[3]!, status: "Needs Followup" };

  it("is open: it runs on, colours its days and is among the open ones", () => {
    expect(isOpen(marked)).toBe(true);
    expect(isOpen({ status: "Closed" })).toBe(false);
    expect(covers(marked, "2026-12-20")).toBe(true);
    expect(dayState([marked], "ret2222", "2026-12-20", "ok")).toBe("medium");
    const kept = (status: IssueFilter["status"]) => filterIssues([marked, ISSUES[1]!], { ...ANY, status }).map((i) => i.id);
    expect(kept("Open")).toEqual(["d"]);
    expect(kept("Needs Followup")).toEqual(["d"]);
    expect(kept("Closed")).toEqual(["b"]);
  });
});

describe("ordering the issues", () => {
  const named = (id: string) => (id === "ret1111" ? { label: "Ada", type: "Lab" } : { label: id, type: null });
  const order = (key: Parameters<typeof sortIssues>[1]["key"], dir: "asc" | "desc" = "asc") =>
    sortIssues(ISSUES, { key, dir }, named).map((i) => i.id);

  it("runs severity from High down, and back", () => {
    expect(order("severity")).toEqual(["a", "b", "d", "c"]);
    expect(order("severity", "desc")).toEqual(["c", "d", "a", "b"]);
  });

  it("orders by a date, by who the node is, and by its type", () => {
    expect(order("occurred")).toEqual(["c", "b", "a", "d"]);
    expect(order("node")).toEqual(["a", "b", "c", "d"]);
    expect(order("type", "desc")).toEqual(["a", "b", "c", "d"]);
  });

  it("puts an issue with no value last either way", () => {
    expect(order("closed_on").slice(0, 2)).toEqual(["b", "c"]);
    expect(order("closed_on", "desc").slice(0, 2)).toEqual(["c", "b"]);
  });
});

describe("an issue's graph", () => {
  it("is the figure that shows it", () => {
    expect(figureFor("Offline")).toBe("pct_online");
    expect(figureFor("Acknowledged: Offline")).toBe("pct_online");
    expect(figureFor("Tracker: needs tuning")).toBe("tracks_4h");
    expect(figureFor("Radio: losing data")).toBe("radioShare24h");
    expect(figureFor("Repeated deployment failures")).toBe("failed_deployments");
    expect(figureFor("OS version differs from fleet")).toBe("days_on_os");
    expect(figureFor("No name tag")).toBe("issues");
  });

  it("opens the explorer on that figure for that node, and is none for the fleet's own", () => {
    expect(graphLink(ISSUES[3]!)).toBe("/fleet-visualization?view=explorer&y=tracks_4h&node=ret2222");
    expect(graphLink({ ...ISSUES[0]!, node_id: "(fleet)" })).toBeNull();
  });
});

describe("the Fleet Issues page", () => {
  const FLEET = { mirror: {}, counts: {}, rows: [{ node_id: "ret1111", node_ref: "nde1111", status: "active" }] } as unknown as AdminFleet;

  beforeEach(() => {
    vi.mocked(api.adminFleet).mockResolvedValue(FLEET);
    vi.mocked(api.adminNodeReports).mockResolvedValue([]);
    vi.mocked(api.nodes).mockResolvedValue({ nodes: {} });
    vi.mocked(api.analytics).mockResolvedValue({ nodes: {} });
    vi.mocked(api.adminFleetPerformance).mockResolvedValue({ nodes: [] });
    vi.mocked(api.adminFleetData).mockResolvedValue({ nodes: { ret1111: { owner: "Ada", system_name: "Birchwood B", type: "Lab", contact: "ada@example.com" } }, types: [] });
    vi.mocked(api.adminFleetIssues).mockResolvedValue({ issues: ISSUES });
  });

  afterEach(() => vi.clearAllMocks());

  const open = (at = "/fleet-issues") =>
    render(
      <MemoryRouter initialEntries={[at]}>
        <FleetIssuesPage />
      </MemoryRouter>,
    );

  it("is on the admin console alone", () => {
    const paths = (isAdmin: boolean) => consoleRoutes(isAdmin, { syntheticFleet: false }).map((r) => r.path);
    expect(paths(true)).toContain("/fleet-issues");
    expect(paths(false)).not.toContain("/fleet-issues");
  });

  it("lists the issues with who each node belongs to", async () => {
    open();
    expect(await screen.findByText("Tracker: no data")).toBeTruthy();
    expect(screen.getByLabelText("2 issues")).toBeTruthy();
    expect(screen.getAllByText("Birchwood B").length).toBe(1);
    expect(screen.getAllByText("Lab").length).toBe(1);
    expect(screen.getByText("antenna down, expected")).toBeTruthy();
  });

  it("opens on the open issues, the worst first", async () => {
    open();
    await screen.findByText("Tracker: no data");
    expect((screen.getByLabelText("Filter by status") as HTMLSelectElement).value).toBe("Open");
    expect(Array.from(document.querySelectorAll(".fleet-issues tbody tr td:nth-child(8)"), (td) => td.textContent)).toEqual([
      "Offline",
      "Tracker: no data",
    ]);
  });

  it("opens filtered to the node and day in the address", async () => {
    open("/fleet-issues?node=ret1111&day=2026-11-22&status=all");
    expect(await screen.findByLabelText("2 issues")).toBeTruthy();
    expect((screen.getByLabelText("Filter by node") as HTMLSelectElement).value).toBe("ret1111");
    expect((screen.getByLabelText("Filter by day") as HTMLInputElement).value).toBe("2026-11-22");
    expect(screen.queryByText("Tracker: no data")).toBeNull();
  });

  it("widens again when the filters are cleared", async () => {
    open("/fleet-issues?node=ret1111&day=2026-11-22&status=all");
    await screen.findByLabelText("2 issues");
    fireEvent.change(screen.getByLabelText("Filter by day"), { target: { value: "" } });
    expect(await screen.findByLabelText("3 issues")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(await screen.findByLabelText("2 issues")).toBeTruthy();
  });

  const firstIssue = () => document.querySelector(".fleet-issues tbody tr td:nth-child(8)")!.textContent;

  it("puts the list in order of a column when its header is clicked, and turns it round on the next", async () => {
    open();
    await screen.findByText("Tracker: no data");
    fireEvent.click(screen.getByRole("button", { name: "Issue" }));
    expect(firstIssue()).toBe("Offline");
    fireEvent.click(screen.getByRole("button", { name: "Issue" }));
    expect(firstIssue()).toBe("Tracker: no data");
  });

  it("saves a severity picked in place", async () => {
    vi.mocked(api.adminUpdateFleetIssue).mockResolvedValue({ issue: { ...ISSUES[3]!, severity: "Low" } });
    open();
    const select = (await screen.findByLabelText("Severity of Tracker: no data")) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "Low" } });
    expect(api.adminUpdateFleetIssue).toHaveBeenCalledWith("d", { severity: "Low" });
    await waitFor(() => expect((screen.getByLabelText("Severity of Tracker: no data") as HTMLSelectElement).value).toBe("Low"));
  });

  it("closes an issue from its status, and it leaves the open list", async () => {
    vi.mocked(api.adminUpdateFleetIssue).mockResolvedValue({ issue: { ...ISSUES[3]!, status: "Closed", closed_on: "2026-12-07" } });
    open();
    fireEvent.change(await screen.findByLabelText("Status of Tracker: no data"), { target: { value: "Closed" } });
    expect(api.adminUpdateFleetIssue).toHaveBeenCalledWith("d", { status: "Closed" });
    await waitFor(() => expect(screen.queryByText("Tracker: no data")).toBeNull());
  });

  it("marks an issue to follow up, and it stays among the open ones", async () => {
    const marked = { ...ISSUES[3]!, status: "Needs Followup" };
    vi.mocked(api.adminUpdateFleetIssue).mockResolvedValue({ issue: marked });
    open();
    fireEvent.change(await screen.findByLabelText("Status of Tracker: no data"), { target: { value: "Needs Followup" } });
    expect(api.adminUpdateFleetIssue).toHaveBeenCalledWith("d", { status: "Needs Followup" });
    await waitFor(() =>
      expect((screen.getByLabelText("Status of Tracker: no data") as HTMLSelectElement).value).toBe("Needs Followup"),
    );
    expect(screen.getByLabelText("2 issues")).toBeTruthy();
  });

  it("lists only those marked to follow up when asked", async () => {
    vi.mocked(api.adminFleetIssues).mockResolvedValue({
      issues: ISSUES.map((issue) => (issue.id === "d" ? { ...issue, status: "Needs Followup" } : issue)),
    });
    open("/fleet-issues?status=Needs%20Followup");
    expect(await screen.findByLabelText("1 issues")).toBeTruthy();
    expect(screen.getByText("Tracker: no data")).toBeTruthy();
    expect((screen.getByLabelText("Filter by status") as HTMLSelectElement).value).toBe("Needs Followup");
  });

  it("marks an issue as having a known reason, and takes the mark off", async () => {
    vi.mocked(api.adminUpdateFleetIssue).mockResolvedValue({ issue: { ...ISSUES[3]!, known: true } });
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Known reason for Tracker: no data" }));
    expect(api.adminUpdateFleetIssue).toHaveBeenCalledWith("d", { known: true });
    const mark = await screen.findByRole("button", { name: "Known reason for Tracker: no data", pressed: true });
    fireEvent.click(mark);
    expect(api.adminUpdateFleetIssue).toHaveBeenLastCalledWith("d", { known: false });
  });

  it("holds an issue's controls while its save is on its way, so a second press is not a second save", async () => {
    let land: (value: unknown) => void = () => {};
    vi.mocked(api.adminUpdateFleetIssue).mockReturnValue(new Promise((resolve) => (land = resolve)));
    open();
    const mark = await screen.findByRole("button", { name: "Known reason for Tracker: no data" });
    fireEvent.click(mark);
    fireEvent.click(mark);
    expect(api.adminUpdateFleetIssue).toHaveBeenCalledOnce();
    expect((mark as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByLabelText("Severity of Tracker: no data") as HTMLSelectElement).disabled).toBe(true);
    expect((screen.getByLabelText("Status of Tracker: no data") as HTMLSelectElement).disabled).toBe(true);

    await act(async () => land({ issue: { ...ISSUES[3]!, known: true } }));
    const marked = await screen.findByRole("button", { name: "Known reason for Tracker: no data", pressed: true });
    expect((marked as HTMLButtonElement).disabled).toBe(false);
  });

  describe("after a row is edited", () => {
    const severity = () => (screen.getByLabelText("Severity of Tracker: no data") as HTMLSelectElement).value;
    const edit = async () => {
      vi.mocked(api.adminUpdateFleetIssue).mockResolvedValue({ issue: { ...ISSUES[3]!, severity: "Low" } });
      open();
      fireEvent.change(await screen.findByLabelText("Severity of Tracker: no data"), { target: { value: "Low" } });
      await waitFor(() => expect(severity()).toBe("Low"));
    };
    const withSeverity = (value: string) => ({ issues: ISSUES.map((i) => (i.id === "d" ? { ...i, severity: value } : i)) });

    beforeEach(() => vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] }));
    afterEach(() => vi.useRealTimers());

    it("follows the server again from the next load", async () => {
      await edit();
      vi.mocked(api.adminFleetIssues).mockResolvedValue(withSeverity("High"));
      await act(() => vi.advanceTimersByTimeAsync(300_000));

      await waitFor(() => expect(severity()).toBe("High"));
    });

    it("keeps the edit over a load that was asked for before it was saved", async () => {
      vi.mocked(api.adminUpdateFleetIssue).mockResolvedValue({ issue: { ...ISSUES[3]!, severity: "Low" } });
      open();
      const select = await screen.findByLabelText("Severity of Tracker: no data");
      let land: (value: unknown) => void = () => {};
      vi.mocked(api.adminFleetIssues).mockReturnValue(new Promise((resolve) => (land = resolve)) as never);
      await act(() => vi.advanceTimersByTimeAsync(300_000));
      fireEvent.change(select, { target: { value: "Low" } });
      await waitFor(() => expect(severity()).toBe("Low"));

      await act(async () => land({ issues: ISSUES }));

      expect(severity()).toBe("Low");
      vi.mocked(api.adminFleetIssues).mockResolvedValue(withSeverity("High"));
      await act(() => vi.advanceTimersByTimeAsync(300_000));
      await waitFor(() => expect(severity()).toBe("High"));
    });
  });

  it("gives each system's contact beside its owner, and a dash where none is kept", async () => {
    open();
    await screen.findByText("Tracker: no data");
    const headers = screen.getAllByRole("columnheader").map((th) => th.textContent);
    expect(headers.indexOf("Contact Email/DiscordAccount")).toBe(headers.findIndex((h) => h?.startsWith("Owner")) + 1);
    const contacts = Array.from(document.querySelectorAll("td.fleet-issues-contact")).map((td) => td.textContent);
    expect(contacts.some((text) => text?.startsWith("ada@example.com"))).toBe(true);
    expect(contacts).toContain("—");
  });

  it("breaks a long contact inside its own column and puts the account under it", async () => {
    vi.mocked(api.adminFleet).mockResolvedValue({
      ...FLEET,
      rows: FLEET.rows.map((row) => ({ ...row, claim_email: "owner@example.com" })),
    } as AdminFleet);
    open();
    await screen.findByText("Tracker: no data");
    const cell = Array.from(document.querySelectorAll("td.fleet-issues-contact")).find((td) =>
      td.textContent?.startsWith("ada@example.com"),
    )!;
    expect(cell.querySelector(".fleet-issues-sub")?.textContent).toBe("owner@example.com");
    expect(cell.getAttribute("title")).toBe("ada@example.com\nowner@example.com");
  });

  it("opens Fleet Data on the one system from its owner and name", async () => {
    open();
    await screen.findByText("Tracker: no data");
    expect(screen.getByRole("link", { name: "Fleet Data for Ada" }).getAttribute("href")).toBe("/fleet-data?q=ret1111");
  });

  it("leaves an empty follow-up blank, and still opens it to write one", async () => {
    open();
    await screen.findByText("Tracker: no data");
    expect(screen.queryByText("Add a follow-up")).toBeNull();
    const blank = screen.getByRole("button", { name: "Edit the follow-up on Tracker: no data" });
    expect(blank.textContent).toBe("");
    fireEvent.click(blank);
    expect(screen.getByLabelText("Follow-up on Tracker: no data")).toBeTruthy();
  });

  it("asks only for who each node is, not for its figures", async () => {
    open();
    await screen.findByText("Tracker: no data");
    expect(vi.mocked(api.adminFleet)).toHaveBeenCalledOnce();
    expect(vi.mocked(api.adminFleetData)).toHaveBeenCalledOnce();
    for (const figures of [api.adminNodeReports, api.nodes, api.analytics, api.adminFleetPerformance]) {
      expect(vi.mocked(figures)).not.toHaveBeenCalled();
    }
  });

  describe("syncing a run of the fleet check", () => {
    const choose = (content: string) =>
      fireEvent.change(screen.getByLabelText("Sync fleet check: choose a file"), {
        target: { files: [new File([content], "run.json", { type: "application/json" })] },
      });

    it("sends the run, says what came of it and reads the issues again", async () => {
      vi.mocked(api.adminSyncFleetCheck).mockResolvedValue({ opened: 20, kept: 51, closed: 9, left: 12 });
      open();
      await screen.findByText("Tracker: no data");
      choose('{"date":"2026-12-14","issues":[]}');

      expect(await screen.findByText("Fleet check synced: 20 opened, 51 kept, 9 closed.")).toBeTruthy();
      expect(api.adminSyncFleetCheck).toHaveBeenCalledExactlyOnceWith({ date: "2026-12-14", issues: [] });
      await waitFor(() => expect(vi.mocked(api.adminFleetIssues)).toHaveBeenCalledTimes(2));
    });

    it("says how many devices' Mender details the run brought, where it brought any", async () => {
      vi.mocked(api.adminSyncFleetCheck).mockResolvedValue({ opened: 1, kept: 2, closed: 0, left: 0, mender: 32 });
      open();
      await screen.findByText("Tracker: no data");
      choose('{"date":"2026-12-14","issues":[]}');

      expect(
        await screen.findByText("Fleet check synced: 1 opened, 2 kept, 0 closed. Mender details stored for 32 devices."),
      ).toBeTruthy();
    });

    it("says why when it is refused, and when the file is not JSON", async () => {
      vi.mocked(api.adminSyncFleetCheck).mockRejectedValue(new Error("the run has no issues"));
      open();
      await screen.findByText("Tracker: no data");
      choose("{}");
      expect(await screen.findByText("Not sent: the run has no issues")).toBeTruthy();

      choose("nope");
      expect(await screen.findByText("Not sent: run.json is not a JSON file")).toBeTruthy();
      expect(api.adminSyncFleetCheck).toHaveBeenCalledOnce();
    });

    it("is the only file the page takes", async () => {
      open();
      await screen.findByText("Tracker: no data");
      expect(screen.queryByRole("button", { name: /import/i })).toBeNull();
    });
  });

  it("saves a follow-up written in place", async () => {
    vi.mocked(api.adminUpdateFleetIssue).mockResolvedValue({ issue: { ...ISSUES[3]!, follow_up: "retuned" } });
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Edit the follow-up on Tracker: no data" }));
    const box = screen.getByLabelText("Follow-up on Tracker: no data");
    fireEvent.change(box, { target: { value: " retuned " } });
    fireEvent.blur(box);
    expect(api.adminUpdateFleetIssue).toHaveBeenCalledWith("d", { follow_up: "retuned" });
    expect(await screen.findByText("retuned")).toBeTruthy();
  });

  it("says so when a change is refused", async () => {
    vi.mocked(api.adminUpdateFleetIssue).mockRejectedValue(new Error("severity must be one of High, Medium, Low, Info"));
    open();
    fireEvent.change(await screen.findByLabelText("Severity of Tracker: no data"), { target: { value: "Low" } });
    expect(await screen.findByText(/severity must be one of/)).toBeTruthy();
  });

  it("opens the issue categories: what the severities mean, the special rules, and how each issue is rated", async () => {
    vi.mocked(api.adminFleetIssues).mockResolvedValue({
      issues: ISSUES,
      levels: [{ severity: "High", meaning: "Act this week." }],
      rules: [
        { scope: "Lab systems", rule: "Any open issue is at most Low." },
        { nodes: ["ret1111", "ret9999"], rule: "Offline is Info and known." },
      ],
      categories: [{ issue: "Offline", severity: "Medium", lab: "Low", when: "No check-in for 48 h." }],
    });
    open();
    await screen.findByText("Tracker: no data");
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Issue categories" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("Act this week.")).toBeTruthy();
    expect(dialog.getByText("Any open issue is at most Low.")).toBeTruthy();
    const rule = dialog.getByText("Offline is Info and known.").closest("tr")!;
    expect(rule.textContent).toContain("Ada, Birchwood B");
    expect(rule.textContent).toContain("ret9999");
    const rated = dialog.getByText("No check-in for 48 h.").closest("tr")!;
    expect(Array.from(rated.querySelectorAll("[data-severity]"), (cell) => cell.textContent)).toEqual(["Medium", "Low"]);
  });

  it("closes the issue categories on a press outside the window", async () => {
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Issue categories" }));
    const dialog = screen.getByRole("dialog");
    fireEvent.mouseDown(within(dialog).getByText("Severity levels"));
    expect(screen.queryByRole("dialog")).toBeTruthy();
    fireEvent.mouseDown(dialog);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says so where nothing is recorded for them", async () => {
    open();
    fireEvent.click(await screen.findByRole("button", { name: "Issue categories" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("No special rules are recorded.")).toBeTruthy();
    expect(dialog.getByText("No issue categories are recorded.")).toBeTruthy();
  });

  it("links each issue to its graph", async () => {
    open();
    const link = await screen.findByRole("link", { name: "Graph Tracker: no data for ret2222" });
    expect(link.getAttribute("href")).toBe("/fleet-visualization?view=explorer&y=tracks_4h&node=ret2222");
  });

  it("says so when the issues cannot be read, and still loads", async () => {
    vi.mocked(api.adminFleetIssues).mockRejectedValue(new Error("500"));
    open();
    expect(await screen.findByText(/Could not load the fleet.s issues/)).toBeTruthy();
  });
});
