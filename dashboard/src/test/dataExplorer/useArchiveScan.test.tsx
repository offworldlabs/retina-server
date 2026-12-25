import { act, renderHook, waitFor } from "@testing-library/react";
import { HttpError } from "@retina/shared";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ArchiveFile } from "../../pages/user/dataExplorer/keys";
import { MAX_INFLIGHT, useArchiveScan } from "../../pages/user/dataExplorer/useArchiveScan";

const { fetchMock } = vi.hoisted(() => ({ fetchMock: vi.fn() }));
vi.mock("../../pages/user/dataExplorer/archive", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  fetchDayListing: fetchMock,
}));

const file = (day: string, node = "ret-a"): ArchiveFile => ({
  key: `${day}/${node}/part.parquet`,
  name: "part.parquet",
  node,
  day,
  size: 10,
  endMs: Date.parse(`${day}T01:00:00Z`),
  startMs: Date.parse(`${day}T00:00:00Z`),
  firstFrameMs: null, publishedLat: null, publishedLon: null,
});

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (r: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  fetchMock.mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("useArchiveScan", () => {
  it("lists every day in the range", async () => {
    fetchMock.mockImplementation((day: string) => Promise.resolve([file(day)]));
    const days = ["2026-09-15", "2026-09-16"];
    const { result } = renderHook(() => useArchiveScan(days, null));

    await waitFor(() => expect(result.current.files.size).toBe(2));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("holds no more than three listings in flight", async () => {
    const gates = Array.from({ length: 5 }, () => deferred<ArchiveFile[]>());
    let issued = 0;
    fetchMock.mockImplementation(() => gates[issued++].promise);

    const days = ["2026-09-13", "2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17"];
    renderHook(() => useArchiveScan(days, null));

    await waitFor(() => expect(issued).toBe(MAX_INFLIGHT));
    await act(async () => gates[0].resolve([]));
    await waitFor(() => expect(issued).toBe(MAX_INFLIGHT + 1));
  });

  it("scopes to one node when exactly one is selected", async () => {
    fetchMock.mockResolvedValue([]);
    renderHook(() => useArchiveScan(["2026-09-17"], new Set(["ret-a"])));
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchMock.mock.calls[0][1]).toBe("ret-a");
  });

  it("lists the whole day when nothing has been selected", async () => {
    fetchMock.mockResolvedValue([file("2026-09-17", "ret-a")]);
    const { result } = renderHook(() => useArchiveScan(["2026-09-17"], null));
    await waitFor(() => expect(result.current.nodeIds.size).toBe(1));
    // Exactly one node has now been discovered. That is a fact about what has
    // loaded, not a selection of one, and must not have narrowed the request.
    expect(fetchMock.mock.calls[0][1]).toBeNull();
  });

  it("does not list the day again when one node is discovered", async () => {
    fetchMock.mockResolvedValue([file("2026-09-17", "ret-a")]);
    const { result } = renderHook(() => useArchiveScan(["2026-09-17"], null));
    await waitFor(() => expect(result.current.nodeIds.size).toBe(1));
    await act(async () => {});
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("reuses a whole-day listing when the selection narrows to one node", async () => {
    fetchMock.mockResolvedValue([file("2026-09-17", "ret-a")]);
    const { rerender } = renderHook(({ sel }) => useArchiveScan(["2026-09-17"], sel), {
      initialProps: { sel: null as Set<string> | null },
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    rerender({ sel: new Set(["ret-a"]) });
    await act(async () => {});
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("records a failed day and lists it again on retry", async () => {
    fetchMock.mockRejectedValueOnce(new Error("HTTP 503"));
    const { result } = renderHook(() => useArchiveScan(["2026-09-17"], null));

    await waitFor(() => {
      const entry = result.current.entries.get("2026-09-17|*");
      expect(entry.status).toBe("error");
      expect(entry.error).toContain("HTTP 503");
    });

    fetchMock.mockResolvedValueOnce([file("2026-09-17")]);
    act(() => result.current.retry("2026-09-17"));
    await waitFor(() =>
      expect(result.current.entries.get("2026-09-17|*").status).toBe("done"),
    );
  });

  it("collects node ids from the keys it sees", async () => {
    fetchMock.mockResolvedValue([file("2026-09-17", "ret-a"), file("2026-09-17", "ret-b")]);
    const { result } = renderHook(() => useArchiveScan(["2026-09-17"], null));
    await waitFor(() => expect(result.current.nodeIds).toEqual(new Set(["ret-a", "ret-b"])));
  });

  it("keeps files it has already seen when the range moves off them", async () => {
    fetchMock.mockImplementation((day: string) => Promise.resolve([file(day)]));
    const { result, rerender } = renderHook(({ days }) => useArchiveScan(days, null), {
      initialProps: { days: ["2026-09-16"] },
    });
    await waitFor(() => expect(result.current.files.size).toBe(1));

    rerender({ days: ["2026-09-17"] });
    await waitFor(() => expect(result.current.files.size).toBe(2));
  });

  it("converges when React double-invokes the mount", async () => {
    fetchMock.mockImplementation((day: string) => Promise.resolve([file(day)]));
    const { result } = renderHook(() => useArchiveScan(["2026-09-17"], null), {
      wrapper: ({ children }) => <StrictMode>{children}</StrictMode>,
    });

    await waitFor(() => expect(result.current.entries.get("2026-09-17|*").status).toBe("done"));
    expect(result.current.files.size).toBe(1);
    expect(result.current.nodeIds).toEqual(new Set(["ret-a"]));
  });

  it("refetches the whole day when the selection widens back to everything", async () => {
    fetchMock.mockResolvedValue([file("2026-09-17", "ret-a")]);
    const { rerender } = renderHook(({ sel }) => useArchiveScan(["2026-09-17"], sel), {
      initialProps: { sel: new Set(["ret-a"]) as Set<string> | null },
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][1]).toBe("ret-a");

    // One node has been seen, but nothing is selected any more, so the
    // scoped listing cannot answer for the whole fleet.
    rerender({ sel: null });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls[1][1]).toBeNull();
  });
});

describe("useArchiveScan, across the two archives", () => {
  it("lists the archive it is asked to", async () => {
    fetchMock.mockResolvedValue([file("2026-09-17")]);
    renderHook(() => useArchiveScan(["2026-09-17"], null, "owner"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][3]).toBe("owner");
  });

  it("asks for nothing while it is held", async () => {
    const { result } = renderHook(() => useArchiveScan(["2026-09-17"], null, null));
    await act(async () => {});
    expect(fetchMock).not.toHaveBeenCalled();
    expect(result.current.entries.size).toBe(0);
    expect(result.current.nodeIds.size).toBe(0);
  });

  it("keeps each archive's listings apart, and does not list one again on coming back", async () => {
    fetchMock.mockImplementation((day: string, _ref: string | null, _signal: AbortSignal, source: string) =>
      Promise.resolve([file(day, source === "owner" ? "nde-roof" : "ret-a")]),
    );
    const { result, rerender } = renderHook(({ source }) => useArchiveScan(["2026-09-17"], null, source), {
      initialProps: { source: "owner" as "owner" | "public" },
    });
    await waitFor(() => expect(result.current.nodeIds).toEqual(new Set(["nde-roof"])));

    rerender({ source: "public" });
    await waitFor(() => expect(result.current.nodeIds).toEqual(new Set(["ret-a"])));
    // The owner's listing is no answer for the network's, nor the other way.
    expect(result.current.entries.get("2026-09-17|*").files.map((f) => f.node)).toEqual(["ret-a"]);

    rerender({ source: "owner" });
    expect(result.current.nodeIds).toEqual(new Set(["nde-roof"]));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    // Which archive listed which key, whichever is on screen.
    expect(result.current.listed.owner.has(file("2026-09-17", "nde-roof").key)).toBe(true);
    expect(result.current.listed.public.has(file("2026-09-17", "ret-a").key)).toBe(true);
    // One map of files across both, so a basket filled in one resolves in the other.
    expect(result.current.files.size).toBe(2);
  });

  it("drops the archive it leaves mid-listing, and lists it afresh on coming back", async () => {
    const gate = deferred<ArchiveFile[]>();
    fetchMock.mockImplementationOnce((_d: string, _r: string | null, signal: AbortSignal) => {
      signal.addEventListener("abort", () => gate.reject(new DOMException("aborted", "AbortError")));
      return gate.promise;
    });
    fetchMock.mockImplementation((day: string) => Promise.resolve([file(day)]));
    const { result, rerender } = renderHook(({ source }) => useArchiveScan(["2026-09-17"], null, source), {
      initialProps: { source: "owner" as "owner" | "public" },
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    rerender({ source: "public" });
    await waitFor(() => expect(result.current.entries.get("2026-09-17|*")?.status).toBe("done"));

    rerender({ source: "owner" });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock.mock.calls[2][3]).toBe("owner");
    await waitFor(() => expect(result.current.entries.get("2026-09-17|*")?.status).toBe("done"));
  });
});

describe("useArchiveScan, an archive that refuses the account", () => {
  const SENTENCE = "This account has no access to the data API.";
  /** The data API's answer to a signed-in account without access. */
  const refused = () => new HttpError(403, "Forbidden", { detail: { reason: "not_entitled", message: SENTENCE } });
  const DAYS = ["2026-09-13", "2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17"];

  it("stops at the first refusal: lets go of every other day, lists none again, and gives the server's sentence", async () => {
    const first = deferred<ArchiveFile[]>();
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation((_d: string, _r: string | null, signal: AbortSignal) => {
      signals.push(signal);
      return signals.length === 1 ? first.promise : new Promise<ArchiveFile[]>(() => {});
    });
    const { result, rerender } = renderHook(({ days }) => useArchiveScan(days, null, "public"), {
      initialProps: { days: DAYS },
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(MAX_INFLIGHT));
    expect(result.current.refusal).toBeNull();

    await act(async () => first.reject(refused()));

    expect(result.current.refusal).toBe(SENTENCE);
    // Not a failure of any one day, and no day left reading as loading.
    expect(result.current.entries.size).toBe(0);
    for (const signal of signals.slice(1)) expect(signal.aborted).toBe(true);
    // The two days still queued never go out, a retry asks for nothing, and
    // neither does another range.
    act(() => result.current.retry("2026-09-13"));
    rerender({ days: ["2026-09-10", "2026-09-11"] });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(fetchMock).toHaveBeenCalledTimes(MAX_INFLIGHT);
    expect(result.current.entries.size).toBe(0);
    expect(result.current.refusal).toBe(SENTENCE);
  });

  it("goes on listing the owner's own archive, which is not behind that gate", async () => {
    fetchMock.mockImplementation((day: string, _r: string | null, _s: AbortSignal, source: string) =>
      source === "owner" ? Promise.resolve([file(day, "nde-roof")]) : Promise.reject(refused()),
    );
    const { result, rerender } = renderHook(({ source }) => useArchiveScan(["2026-09-17"], null, source), {
      initialProps: { source: "public" as "owner" | "public" },
    });
    await waitFor(() => expect(result.current.refusal).toBe(SENTENCE));

    rerender({ source: "owner" });
    await waitFor(() => expect(result.current.entries.get("2026-09-17|*")?.status).toBe("done"));
    expect(result.current.refusal).toBeNull();
    expect(result.current.nodeIds).toEqual(new Set(["nde-roof"]));

    // Back on the network's: still refused, and not asked again.
    rerender({ source: "public" });
    expect(result.current.refusal).toBe(SENTENCE);
    expect(fetchMock.mock.calls.filter((call) => call[3] === "public")).toHaveLength(1);
  });

  it("records any other 403 as that day's failure, to be retried", async () => {
    fetchMock.mockRejectedValueOnce(new HttpError(403, "Forbidden", { detail: "Forbidden" }));
    fetchMock.mockImplementation((day: string) => Promise.resolve([file(day)]));
    const { result } = renderHook(() => useArchiveScan(["2026-09-17"], null, "public"));
    await waitFor(() => expect(result.current.entries.get("2026-09-17|*")?.status).toBe("error"));
    expect(result.current.refusal).toBeNull();

    act(() => result.current.retry("2026-09-17"));
    await waitFor(() => expect(result.current.entries.get("2026-09-17|*")?.status).toBe("done"));
  });
});
