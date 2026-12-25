import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { HttpError } from "@retina/shared";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DataExplorerPage from "../../pages/user/DataExplorerPage";
import { forgetPrivate } from "../../pages/user/dataExplorer/withheld";
import type { OwnedNode } from "../../types";
import { resetAuth, setAuth } from "../fakeAuth";
import { ownedNode } from "../fixtures/ownedNode";

const { requestMock } = vi.hoisted(() => ({ requestMock: vi.fn() }));
// The errors are the shared client's own, so the page reads a refusal off a
// real HttpError as it does in the console.
vi.mock("@retina/shared", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@retina/shared")>()),
  request: requestMock,
}));
vi.mock("../../context/AuthContext", async () => ({ useAuth: (await import("../fakeAuth")).useFakeAuth }));

/**
 * The network's archive answers only an account with API access: a
 * contributor whose node reports data, or one an administrator granted it.
 * Any other signed-in account is refused with a 403 that names why. The
 * owner's own archive is not behind that gate, so an owner without access
 * still reads their own nodes' files.
 */

const DAY = "2026-09-17";
const ADA = { id: "7", email: "ada@example.com", name: "Ada" };

const ROOF = ownedNode({ node_id: "retroof0001", node_ref: "nderoof00000001", name: "Roof", location_private: true });
const MAST = ownedNode({ node_id: "retmast0001", node_ref: "ndemast00000001", name: "Mast" });
const HILL = "ndehill00000001";

const keyOf = (day: string, ref: string) =>
  `year=${day.slice(0, 4)}/month=${day.slice(5, 7)}/day=${day.slice(8, 10)}/node_ref=${ref}/part-${ref.slice(3, 7)}.parquet`;

const OWNER_LISTING = "/api/auth/me/archive?";
const NETWORK_LISTING = "/api/data/archive?";

function listing(url: string, refs: string[]) {
  const q = new URL(url, "http://localhost").searchParams;
  const day = (q.get("date") ?? "").replace(/\//g, "-");
  const only = q.get("node_ref");
  const files = refs
    .filter((ref) => !only || ref === only)
    .map((ref) => ({ key: keyOf(day, ref), size_bytes: 1024, modified: `${day}T06:00:00Z` }));
  return Promise.resolve({ files, count: files.length, total: files.length });
}

const SENTENCE = "This account has no access to the data API. Contribute data from a node, or ask for a grant.";
const refused = (reason = "not_entitled") =>
  new HttpError(403, "Forbidden", { detail: { reason, message: SENTENCE } });

/** The server, by route, for an account the data API refuses unless `entitled`. */
function serve({ mine = [ROOF, MAST] as OwnedNode[], entitled = false, network = () => Promise.reject(refused()) } = {}) {
  requestMock.mockImplementation((url: string) => {
    if (url === "/api/auth/me/nodes") return Promise.resolve(mine);
    if (url.startsWith(OWNER_LISTING)) return listing(url, [ROOF.node_ref!, MAST.node_ref!]);
    // The radar's list is behind the same gate; the public map's is not.
    if (url === "/api/radar/nodes") return entitled ? Promise.resolve({ nodes: {} }) : Promise.reject(refused());
    if (url === "/api/map/nodes") return Promise.resolve({ nodes: {} });
    if (url.startsWith(NETWORK_LISTING)) return entitled ? listing(url, [MAST.node_ref!, HILL]) : network();
    return Promise.reject(new Error(`unexpected request: ${url}`));
  });
}

const urls = () => requestMock.mock.calls.map((c) => c[0] as string);
const ownerListings = () => urls().filter((u) => u.startsWith(OWNER_LISTING));
const networkListings = () => urls().filter((u) => u.startsWith(NETWORK_LISTING));

function Where() {
  const { pathname } = useLocation();
  return <output data-testid="path">{pathname}</output>;
}

function renderAt(query: string) {
  return render(
    <MemoryRouter initialEntries={[`/data?${query}`]}>
      <Routes>
        <Route path="/data" element={<DataExplorerPage />} />
        <Route path="/api-access" element={<h1>API access page</h1>} />
      </Routes>
      <Where />
    </MemoryRouter>,
  );
}

const notice = () => screen.getByRole("heading", { name: "API access required" }).closest(".access-required") as HTMLElement;
const elapse = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date(`${DAY}T12:00:00Z`));
  resetAuth();
  setAuth({ user: ADA, loading: false });
  forgetPrivate();
  requestMock.mockReset();
  serve();
  // usePolling logs every failure.
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("DataExplorerPage, signed in without API access", () => {
  it("says in the server's own sentence why the network's archive is closed, and links to API access", async () => {
    serve({ mine: [] });
    renderAt(`from=${DAY}&to=${DAY}`);

    expect(await screen.findByRole("heading", { name: "API access required" })).toBeInTheDocument();
    expect(notice()).toHaveTextContent(SENTENCE);
    // The page is still the Data Explorer, with nothing listed and no failure per day.
    expect(screen.getByRole("heading", { name: "Data Explorer" })).toBeInTheDocument();
    expect(screen.queryByTestId("de-stat-files")).not.toBeInTheDocument();
    expect(screen.queryByText(/403/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "API access" }));
    expect(screen.getByTestId("path")).toHaveTextContent("/api-access");
  });

  it("stops at the first refusal: the other days of the range are not asked for, then or later", async () => {
    serve({ mine: [] });
    // Seven days, of which the scan lists three at a time.
    renderAt("from=2026-09-11&to=2026-09-17");

    await screen.findByRole("heading", { name: "API access required" });
    expect(networkListings().length).toBeLessThanOrEqual(3);
    const asked = networkListings().length;

    await elapse(10 * 60_000);
    expect(networkListings()).toHaveLength(asked);
  });

  it.each(["lapsed", "grant_ended"])("reads a %s refusal the same way", async (reason) => {
    serve({ mine: [], network: () => Promise.reject(refused(reason)) });
    renderAt(`from=${DAY}&to=${DAY}`);
    await screen.findByRole("heading", { name: "API access required" });
    expect(notice()).toHaveTextContent(SENTENCE);
  });

  it("keeps a 403 that names no reason an ordinary failure of its day, with a retry", async () => {
    serve({ mine: [], network: () => Promise.reject(new HttpError(403, "Forbidden", { detail: "Forbidden" })) });
    renderAt(`from=${DAY}&to=${DAY}`);

    await waitFor(() => expect(screen.getByTestId("de-stat-files")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByText(/1 failed/)).toBeInTheDocument());
    expect(screen.queryByRole("heading", { name: "API access required" })).not.toBeInTheDocument();
  });
});

describe("DataExplorerPage, an owner without API access", () => {
  it("lists their own nodes' archive from the owner's routes as before, asking nothing of the network's", async () => {
    renderAt(`from=${DAY}&to=${DAY}`);

    await waitFor(() => expect(screen.getByTestId("de-stat-files")).toHaveTextContent("2"));
    expect(screen.getByRole("radio", { name: /My nodes/ })).toBeChecked();
    expect(screen.getAllByText(/part-roof/).length).toBeGreaterThan(0);
    expect(ownerListings()).toHaveLength(1);
    expect(networkListings()).toEqual([]);
    expect(screen.queryByRole("heading", { name: "API access required" })).not.toBeInTheDocument();
  });

  it("is shown the refusal on the whole network, and gets their own archive back at the switch", async () => {
    renderAt(`from=${DAY}&to=${DAY}`);
    await waitFor(() => expect(screen.getByTestId("de-stat-files")).toHaveTextContent("2"));

    fireEvent.click(screen.getByRole("radio", { name: /Whole network/ }));
    expect(await screen.findByRole("heading", { name: "API access required" })).toBeInTheDocument();
    expect(notice()).toHaveTextContent(SENTENCE);
    expect(screen.queryByTestId("de-stat-files")).not.toBeInTheDocument();
    // The switch stays, so the way back to their own archive does.
    const mine = screen.getByRole("radio", { name: /My nodes/ });

    fireEvent.click(mine);
    await waitFor(() => expect(screen.getByTestId("de-stat-files")).toHaveTextContent("2"));
    expect(screen.queryByRole("heading", { name: "API access required" })).not.toBeInTheDocument();
    expect(screen.getAllByText(/part-roof/).length).toBeGreaterThan(0);

    // And the network's is not asked again on a second look.
    const asked = networkListings().length;
    fireEvent.click(screen.getByRole("radio", { name: /Whole network/ }));
    expect(await screen.findByRole("heading", { name: "API access required" })).toBeInTheDocument();
    await elapse(60_000);
    expect(networkListings()).toHaveLength(asked);
  });
});

describe("DataExplorerPage, an account with API access", () => {
  it("lists the network's archive exactly as it did", async () => {
    serve({ mine: [], entitled: true });
    renderAt(`from=${DAY}&to=${DAY}`);

    await waitFor(() => expect(screen.getByTestId("de-stat-files")).toHaveTextContent("2"));
    expect(screen.getAllByText(/part-hill/).length).toBeGreaterThan(0);
    expect(screen.queryByRole("heading", { name: "API access required" })).not.toBeInTheDocument();
  });
});
