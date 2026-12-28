/**
 * API smoke tests — hit every key endpoint and assert shape + latency.
 * These run against the API host (staging-api / api.retina.fm / localhost:8000).
 */
import { test, expect, request } from "@playwright/test";
import { hosts } from "../playwright.config";

const API = hosts.api;
// The test router's reads are for operators, and this suite reads them as one.
const API_KEY = process.env.RADAR_API_KEY ?? "";
// The radar reads below answer only a key or a session.
const KEYED = { headers: { "X-API-Key": API_KEY } };
const LATENCY_WARN_MS = 3000; // fail if any endpoint exceeds this

test.describe("API health", () => {
  test("GET /api/health returns {status: ok} or {status: degraded}", async () => {
    const ctx = await request.newContext();
    const t0 = Date.now();
    const res = await ctx.get(`${API}/api/health`);
    const ms = Date.now() - t0;

    expect(res.status()).toBe(200);
    expect(ms).toBeLessThan(LATENCY_WARN_MS);

    const body = await res.json();
    expect(["ok", "degraded"]).toContain(body.status);
  });
});

test.describe("API radar endpoints", () => {
  let ctx: Awaited<ReturnType<typeof request.newContext>>;

  test.beforeAll(async () => {
    ctx = await request.newContext();
  });

  test.afterAll(async () => {
    await ctx.dispose();
  });

  test("GET /api/radar/nodes returns node map with expected shape", async () => {
    const res = await ctx.get(`${API}/api/radar/nodes`, KEYED);
    expect(res.status()).toBe(200);

    const body = await res.json();
    // Top-level must have a `nodes` dict
    expect(body).toHaveProperty("nodes");
    expect(typeof body.nodes).toBe("object");

    // Each node must have required fields
    const nodeEntries = Object.values(body.nodes) as Record<string, unknown>[];
    if (nodeEntries.length > 0) {
      const first = nodeEntries[0];
      expect(first).toHaveProperty("status");
      expect(first).toHaveProperty("is_synthetic");
      expect(first).toHaveProperty("name");
    }
  });

  test("an anonymous read of a gated route is refused", async () => {
    const res = await ctx.get(`${API}/api/radar/nodes`);
    expect(res.status()).toBe(401);
    expect((await res.json()).detail.reason).toBe("missing_credentials");
  });

  // The archive reads sit behind the same gate. Each is asked with parameters
  // its route accepts, so the refusal can only be the gate's.
  test("an anonymous read of the archive is refused", async () => {
    const day = new Date().toISOString().slice(0, 10);
    const to = Date.now();
    const window = `from=${to - 600_000}&to=${to}&bbox=-1,-1,1,1`;
    for (const path of [
      "/api/data/archive?limit=1",
      "/api/data/archive/e2e/no-such-file.parquet",
      `/api/data/tracks?${window}`,
      `/api/data/tracks/availability?from=${day}&to=${day}`,
      `/api/data/detections?${window}`,
      `/api/data/adsb?${window}`,
    ]) {
      const res = await ctx.get(`${API}${path}`);
      expect(res.status(), path).toBe(401);
      expect((await res.json()).detail.reason, path).toBe("missing_credentials");
    }
  });

  test("GET /api/map/nodes lists real nodes only", async () => {
    const res = await ctx.get(`${API}/api/map/nodes`);
    expect(res.status()).toBe(200);
    const body = await res.json();
    expect(typeof body.nodes).toBe("object");
    for (const node of Object.values(body.nodes) as Record<string, unknown>[]) {
      expect(node.is_synthetic).toBe(false);
    }
  });

  test("GET /api/radar/analytics returns analytics with nodes map", async () => {
    const res = await ctx.get(`${API}/api/radar/analytics`, KEYED);
    expect(res.status()).toBe(200);

    const body = await res.json();
    expect(body).toHaveProperty("nodes");
    expect(typeof body.nodes).toBe("object");
  });

  test("GET /api/radar/analytics?real_only=true filters to non-synthetic nodes", async () => {
    const res = await ctx.get(`${API}/api/radar/analytics?real_only=true`, KEYED);
    expect(res.status()).toBe(200);

    const body = await res.json();
    expect(body).toHaveProperty("nodes");
    const nodes = Object.values(body.nodes) as Record<string, unknown>[];
    // Every node in the real_only response must not be synthetic
    // (nodes from /api/radar/analytics carry is_synthetic via the nodes map)
    for (const node of nodes) {
      // is_synthetic may be present or omitted depending on API version
      if ("is_synthetic" in node) {
        expect(node.is_synthetic).toBe(false);
      }
    }
  });

  test("GET /api/radar/association/overlaps returns filtered overlap list", async () => {
    const res = await ctx.get(`${API}/api/radar/association/overlaps`, KEYED);
    expect(res.status()).toBe(200);

    const body = await res.json();
    expect(body).toHaveProperty("overlaps");
    expect(Array.isArray(body.overlaps)).toBe(true);

    // All returned overlaps must have has_overlap: true (server-side filter)
    for (const overlap of body.overlaps as Record<string, unknown>[]) {
      expect(overlap.has_overlap).toBe(true);
      expect(overlap).toHaveProperty("node_a");
      expect(overlap).toHaveProperty("node_b");
    }
  });

  test("GET /api/radar/data/aircraft.json returns tar1090-compatible aircraft list", async () => {
    const res = await ctx.get(`${API}/api/radar/data/aircraft.json`, KEYED);
    expect(res.status()).toBe(200);

    const body = await res.json();
    expect(body).toHaveProperty("aircraft");
    expect(Array.isArray(body.aircraft)).toBe(true);
    // tar1090 format: each aircraft has at minimum a hex field
    for (const ac of (body.aircraft as Record<string, unknown>[]).slice(0, 5)) {
      expect(ac).toHaveProperty("hex");
    }
  });

  // Open to anyone, so the assertion here is about what it says rather than
  // whether it speaks. Its rows carry node_ref and the metrics
  // /api/radar/analytics already publishes; the miss-detection counts are
  // withheld, because nothing else serves those per node without a session.
  // Asserted at the edge and not only in the backend suite: this is the
  // hostname a stranger would actually reach.
  test("GET /api/radar/leaderboard answers an anonymous caller", async () => {
    const res = await ctx.get(`${API}/api/radar/leaderboard`);
    expect(res.status()).toBe(200);
    const body = await res.json();
    expect(Array.isArray(body.leaderboard)).toBe(true);
  });

  test("GET /api/radar/leaderboard withholds the miss counts from one", async () => {
    const res = await ctx.get(`${API}/api/radar/leaderboard`);
    const rows = (await res.json()).leaderboard as Record<string, unknown>[];
    // Skipped rather than passed vacuously on an environment with no nodes: an
    // empty list cannot tell a withheld field from an absent row.
    test.skip(rows.length === 0, "no nodes are reporting to this environment");
    for (const row of rows) {
      expect(row).toHaveProperty("node_ref");
      for (const withheld of ["in_range", "detected_in_range", "missed", "miss_rate"]) {
        expect(row).not.toHaveProperty(withheld);
      }
      expect(row).not.toHaveProperty("node_id");
    }
  });

  test("GET /api/radar/leaderboard rows carry the standing and keep the fit's internals back", async () => {
    const res = await ctx.get(`${API}/api/radar/leaderboard`);
    const rows = (await res.json()).leaderboard as Record<string, unknown>[];
    test.skip(rows.length === 0, "no nodes are reporting to this environment");
    for (const row of rows) {
      for (const key of ["rank", "rank_status", "system_constant_db", "system_constant_sigma_db", "system_constant_bound", "range_50pct_km", "range_50pct_bound"]) {
        expect(row).toHaveProperty(key);
      }
      if (row.rank === null) expect(row.rank_status).not.toBeNull();
      for (const withheld of ["pd_ceiling", "pd_by_class_range_alt", "node_id"]) {
        expect(row).not.toHaveProperty(withheld);
      }
    }
  });

  test("GET /api/radar/analytics/{ref} carries a performance block without the node id or the bearing split", async () => {
    const board = await ctx.get(`${API}/api/radar/leaderboard`);
    const rows = (await board.json()).leaderboard as { node_ref: string }[];
    test.skip(rows.length === 0, "no nodes are reporting to this environment");
    // A listed node can still have no analytics yet, which answers 404.
    let body: Record<string, unknown> | null = null;
    for (const { node_ref } of rows) {
      const res = await ctx.get(`${API}/api/radar/analytics/${encodeURIComponent(node_ref)}`, KEYED);
      if (res.status() === 200) {
        body = await res.json();
        break;
      }
    }
    test.skip(body === null, "no listed node has analytics yet");
    expect(body).toHaveProperty("performance");
    if (body?.performance !== null) {
      expect(body?.performance).not.toHaveProperty("node_id");
      expect(body?.performance).not.toHaveProperty("pd_by_bearing");
    }
  });

  test("GET /api/test/dashboard returns node + server_health + pipeline", async () => {
    const res = await ctx.get(`${API}/api/test/dashboard`, { headers: { "X-API-Key": API_KEY } });
    expect(res.status()).toBe(200);

    const body = await res.json();
    expect(body).toHaveProperty("nodes");
    expect(body).toHaveProperty("server_health");
    expect(body).toHaveProperty("pipeline");

    // Server health must have frame queue metrics
    expect(body.server_health).toHaveProperty("frame_queue_utilization_pct");
    expect(body.server_health).toHaveProperty("frames_dropped");

    // No runaway drops (threshold: <5000 total)
    expect(body.server_health.frames_dropped).toBeLessThan(5000);
  });
});

test.describe("API admin endpoints", () => {
  let ctx: Awaited<ReturnType<typeof request.newContext>>;

  test.beforeAll(async () => {
    ctx = await request.newContext();
  });

  test.afterAll(async () => {
    await ctx.dispose();
  });

  test("GET /api/admin/fleet/performance refuses an anonymous caller", async () => {
    const res = await ctx.get(`${API}/api/admin/fleet/performance`);
    expect(res.status()).toBe(401);
  });

  // Deliberately on the map host, not API: /api/config is served by
  // tower-finder-service through nginx, and only on the vhosts that include
  // snippets/towers-proxy.conf. The api vhost is not one of them — it has no
  // /api/config location and the app behind it no longer implements the route
  // (the monolith's tower stack was deleted with the proxy dedup), so asking
  // API for it is a 404 by design. deploy/tower-contract.sh owns the assertion
  // about what that config must contain; this one only says it is reachable
  // through the edge. Not the towers host either: that answers 200 from
  // tower-finder-service's own edge, which says nothing about our proxy.
  test("GET /api/config is served through the edge with valid shape", async () => {
    const res = await ctx.get(`${hosts.map}/api/config`);
    expect(res.status()).toBe(200);

    const body = await res.json();
    // Must be JSON object — specific shape can vary
    expect(typeof body).toBe("object");
  });
});
