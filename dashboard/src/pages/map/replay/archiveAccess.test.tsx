import { act, cleanup, renderHook } from "@testing-library/react";
import { HttpError, UnauthorizedError } from "@retina/shared";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../../../api/client";
import { SIGNED_OUT_MESSAGE, archiveRefusalOf, refusalMessage } from "./archiveAccess";
import { KEYED } from "./__fixtures__/scenarios";
import { useArchiveReplay } from "./useArchiveReplay";
import { useTrackAvailability } from "./useTrackAvailability";

vi.mock("../../../api/client", () => ({
  api: { archiveTracks: vi.fn(), trackAvailability: vi.fn(), archiveDetections: vi.fn(), archiveAdsb: vi.fn() },
}));
vi.mock("../useUrlHashState", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../useUrlHashState")>()),
  writeArchiveHash: vi.fn(),
}));

/**
 * The archive's four reads (tracks, availability, detections, ADS-B) answer
 * only an account with API access. The replay and the availability strip are
 * mounted here as the map mounts them, each with its requests held, so a
 * refusal can land on any one of them first.
 */

/** The wall clock, and the instant a link opens on, sixteen hours before. */
const WALL = Date.UTC(2026, 9, 19, 12, 0, 0);
const T = Date.UTC(2026, 9, 18, 20, 0, 0);
const BOX = [34.5, -83, 35.5, -82] as const;
const NODES = { current: {} };

/** What the gate answers a request that carries no credentials. */
const signedOut = () =>
  new UnauthorizedError({ detail: { reason: "missing_credentials", message: "Send an API key, or sign in." } });
/** What it answers a signed-in account without API access. */
const NOT_ENTITLED = "API access is for accounts that contribute data: claim a node, or ask for a grant.";
const notEntitled = (reason = "not_entitled") =>
  new HttpError(403, "Forbidden", { detail: { reason, message: NOT_ENTITLED } });
/** Its own 429, whose detail is an object, where the per-address limit's is a string. */
const overTier = (retryAfterMs: number) =>
  new HttpError(
    429,
    "Too Many Requests",
    { detail: { reason: "rate_limited", message: "Too many requests for this account." } },
    retryAfterMs,
  );

interface Held {
  signal: AbortSignal;
  resolve(body: unknown): void;
  reject(err: unknown): void;
}
type Read = "archiveTracks" | "trackAvailability" | "archiveDetections" | "archiveAdsb";
const READS: Read[] = ["archiveTracks", "trackAvailability", "archiveDetections", "archiveAdsb"];
let out: Record<Read, Held[]>;

const asked = () => READS.reduce((n, read) => n + out[read].length, 0);

/** A read that leaves its request out, for the case to answer. */
const hold =
  (read: Read) =>
  (_params: unknown, opts?: { signal?: AbortSignal | null }) =>
    new Promise<never>((resolve, reject) => {
      out[read].push({ signal: opts!.signal!, resolve: resolve as (body: unknown) => void, reject });
    });

interface Props {
  active: boolean;
  t: number | null;
  rev: number;
  bbox: readonly [number, number, number, number] | null;
}

/** The replay and the strip, wired as LiveAircraftMap wires them. */
function useArchive({ active, t, rev, bbox }: Props) {
  const replay = useArchiveReplay({ active, t, spanMin: 15, rev, bbox });
  const availability = useTrackAvailability({
    active: active && replay.refusal === null,
    clockMs: replay.clockMs,
    onRefused: replay.refuse,
  });
  return { replay, availability };
}

function setup(over: Partial<Props> = {}) {
  const initialProps: Props = { active: true, t: T, rev: 0, bbox: BOX, ...over };
  let props = initialProps;
  const hook = renderHook((p: Props) => useArchive(p), { initialProps });
  return {
    result: hook.result,
    rerender(next: Partial<Props>) {
      props = { ...props, ...next };
      hook.rerender(props);
    },
  };
}

const fail = (held: Held, err: unknown) =>
  act(async () => {
    held.reject(err);
  });

const advance = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

/** Everything a visitor can do to the replay from the bar, the toolbar and the address bar. */
async function tryEverything(h: ReturnType<typeof setup>) {
  const { replay } = h.result.current;
  act(() => {
    replay.retry();
    replay.seek(T - 3 * 3_600_000);
    replay.step(30);
    replay.play();
    replay.togglePlay();
    replay.setRate(20);
    replay.setArcs(false, NODES);
    replay.setArcs(true, NODES);
    replay.setAdsb(false);
    replay.setAdsb(true);
    h.result.current.availability.onViewCenter(T - 40 * 86_400_000, 2);
  });
  // Another link, another box, and long enough for any wait, drag or poll to fall due.
  h.rerender({ rev: 1, t: T - 86_400_000 });
  h.rerender({ bbox: [10, 10, 11, 11] });
  await advance(10 * 60_000);
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(WALL);
  out = { archiveTracks: [], trackAvailability: [], archiveDetections: [], archiveAdsb: [] };
  vi.mocked(api.archiveTracks).mockReset().mockImplementation(hold("archiveTracks"));
  vi.mocked(api.trackAvailability).mockReset().mockImplementation(hold("trackAvailability"));
  vi.mocked(api.archiveDetections).mockReset().mockImplementation(hold("archiveDetections"));
  vi.mocked(api.archiveAdsb).mockReset().mockImplementation(hold("archiveAdsb"));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("which failures are the archive refusing the visitor", () => {
  it("reads a 401 as no session, whatever its body", () => {
    expect(archiveRefusalOf(signedOut())).toEqual({ kind: "signed-out" });
    expect(archiveRefusalOf(new UnauthorizedError(null))).toEqual({ kind: "signed-out" });
    expect(refusalMessage({ kind: "signed-out" })).toBe(SIGNED_OUT_MESSAGE);
  });

  it.each(["not_entitled", "lapsed", "grant_ended"])("reads a 403 that names %s as no API access, in the server's words", (reason) => {
    const refusal = archiveRefusalOf(notEntitled(reason));
    expect(refusal).toEqual({ kind: "no-access", message: NOT_ENTITLED });
    expect(refusalMessage(refusal!)).toBe(NOT_ENTITLED);
  });

  it("leaves every other failure as it was: a 403 that names no reason, a 429, a 503, an abort", () => {
    expect(archiveRefusalOf(new HttpError(403, "Forbidden", { detail: "Forbidden" }))).toBeNull();
    expect(archiveRefusalOf(new HttpError(403, "Forbidden", null))).toBeNull();
    expect(archiveRefusalOf(overTier(1_000))).toBeNull();
    expect(archiveRefusalOf(new HttpError(503, "Service Unavailable", null))).toBeNull();
    expect(archiveRefusalOf(new DOMException("The operation was aborted.", "AbortError"))).toBeNull();
  });
});

describe("archive replay opened by a visitor with no session", () => {
  it("says the archive needs a signed-in account, lets go of what is out, and asks for nothing more", async () => {
    const h = setup();
    act(() => {
      h.result.current.replay.setArcs(true, NODES);
      h.result.current.replay.setAdsb(true);
    });
    // One of each: the window, the strip's days, and the two layers' first windows.
    expect(READS.map((read) => out[read].length)).toEqual([1, 1, 1, 1]);

    await fail(out.archiveTracks[0], signedOut());

    const { replay } = h.result.current;
    expect(replay.refusal).toEqual({ kind: "signed-out" });
    expect(replay).toMatchObject({
      status: "error",
      playing: false,
      error: { kind: "unauthorized", status: 401, retryable: false, message: SIGNED_OUT_MESSAGE },
    });
    for (const read of READS.slice(1)) expect(out[read][0].signal.aborted).toBe(true);
    expect(vi.getTimerCount()).toBe(0);

    await tryEverything(h);

    expect(asked()).toBe(4);
    expect(h.result.current.replay.refusal).toEqual({ kind: "signed-out" });
    expect(h.result.current.replay.playing).toBe(false);
    expect(h.result.current.availability.status).toBe("idle");
  });

  it("is closed by the strip's 401 too, before the window around the clock was ever asked for", async () => {
    // No box from the map yet, so only the strip has asked.
    const h = setup({ bbox: null });
    expect(READS.map((read) => out[read].length)).toEqual([0, 1, 0, 0]);

    await fail(out.trackAvailability[0], signedOut());

    expect(h.result.current.replay.refusal).toEqual({ kind: "signed-out" });
    h.rerender({ bbox: BOX });
    await tryEverything(h);
    expect(asked()).toBe(1);
  });

  it("is closed by a layer's 401 as by the window's", async () => {
    const h = setup();
    act(() => h.result.current.replay.setArcs(true, NODES));
    await act(async () => {
      out.archiveTracks[0].resolve(KEYED.known);
    });
    expect(h.result.current.replay.status).toBe("ready");

    await fail(out.archiveDetections[0], signedOut());

    expect(h.result.current.replay.refusal).toEqual({ kind: "signed-out" });
    const before = asked();
    await tryEverything(h);
    expect(asked()).toBe(before);
  });

  it("asks afresh on the next stay in archive mode", async () => {
    const h = setup();
    await fail(out.archiveTracks[0], signedOut());
    expect(h.result.current.replay.refusal).not.toBeNull();

    // Back to live, which ends the session and the refusal with it.
    h.rerender({ active: false, t: null });
    expect(h.result.current.replay.refusal).toBeNull();
    expect(asked()).toBe(2);

    h.rerender({ active: true, t: T, rev: 1 });
    expect(out.archiveTracks).toHaveLength(2);
    expect(out.trackAvailability).toHaveLength(2);
    expect(h.result.current.replay).toMatchObject({ refusal: null, status: "loading", error: null });
  });
});

describe("archive replay opened by an account without API access", () => {
  it("says so in the server's own sentence, and asks for nothing more", async () => {
    const h = setup();
    await fail(out.archiveTracks[0], notEntitled());

    expect(h.result.current.replay.refusal).toEqual({ kind: "no-access", message: NOT_ENTITLED });
    expect(h.result.current.replay.error).toMatchObject({ kind: "refused", status: 403, retryable: false, message: NOT_ENTITLED });
    expect(out.trackAvailability[0].signal.aborted).toBe(true);

    await tryEverything(h);
    expect(asked()).toBe(2);
  });

  it("keeps a 403 that names no reason an ordinary failure, with its retry", async () => {
    const h = setup();
    await fail(out.archiveTracks[0], new HttpError(403, "Forbidden", { detail: "Forbidden" }));

    expect(h.result.current.replay).toMatchObject({ refusal: null, status: "error", error: { kind: "refused", status: 403 } });
    act(() => h.result.current.replay.retry());
    expect(out.archiveTracks).toHaveLength(2);
  });
});

describe("the gate's own 429, whose detail is an object", () => {
  it("is waited out by the window as the per-address limit's is, then asked for again once", async () => {
    const h = setup();
    await fail(out.archiveTracks[0], overTier(7_000));

    expect(h.result.current.replay).toMatchObject({ status: "waiting", error: null, refusal: null });
    await advance(6_999);
    expect(out.archiveTracks).toHaveLength(1);
    await advance(1);
    expect(out.archiveTracks).toHaveLength(2);
    expect(h.result.current.replay.status).toBe("loading");
  });

  it("is waited out by the strip and by each layer", async () => {
    const h = setup();
    act(() => {
      h.result.current.replay.setArcs(true, NODES);
      h.result.current.replay.setAdsb(true);
    });
    await fail(out.trackAvailability[0], overTier(3_000));
    await fail(out.archiveDetections[0], overTier(3_000));
    await fail(out.archiveAdsb[0], overTier(3_000));

    expect(h.result.current.availability).toMatchObject({ status: "waiting", error: null });
    expect(h.result.current.replay).toMatchObject({ refusal: null, arcs: { status: "waiting" }, adsb: { status: "waiting" } });
    await advance(3_000);
    expect(READS.map((read) => out[read].length)).toEqual([1, 2, 2, 2]);
  });
});
