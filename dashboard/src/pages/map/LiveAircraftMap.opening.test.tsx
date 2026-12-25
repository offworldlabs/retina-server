import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import LiveAircraftMap from "./LiveAircraftMap";
import { MapThemeProvider } from "./useMapTheme";

// The whole public map on a real Leaflet map: where it opens, and where it
// opens the next time. The view is read off the URL hash, which mirrors it.

vi.mock("../../context/AuthContext", () => ({
  useAuth: () => ({ user: null, loading: false, syntheticFleet: false }),
}));

vi.setConfig({ testTimeout: 20_000 });

// The spread that put the first-data fit in the Atlantic: California, Atlanta, London.
const area = (lat: number, lon: number) => ({
  is_synthetic: false,
  detection_area: { rx: { lat, lon }, tx: { lat, lon }, beam_azimuth_deg: 0, beam_width_deg: 42, max_range_km: 50 },
});
const NODES = { nodes: { west: area(38.5, -121.5), south: area(33.9, -84.7), london: area(51.5, 0) } };
const ATLANTA = "#lat=33.7500&lon=-84.3900&z=9";

class Socket {
  readyState = 0;
  close() { this.readyState = 3; }
}

let locate: ReturnType<typeof vi.fn>;
beforeEach(() => {
  window.localStorage.clear();
  locate = vi.fn((found) => found({ coords: { latitude: 42.36123, longitude: -71.05789 } }));
  vi.stubGlobal("navigator", Object.assign(Object.create(window.navigator), { geolocation: { getCurrentPosition: locate } }));
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("fetch", vi.fn(async (url: string) => new Response(
    JSON.stringify(url.includes("/map/nodes") ? NODES : { aircraft: [] }),
    { headers: { "Content-Type": "application/json" } },
  )));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** Opens the map as a fresh page load would, and waits out the first data and the hash writer. */
async function visit(hash = "") {
  cleanup();
  window.history.replaceState(null, "", `/map${hash}`);
  render(<MapThemeProvider><LiveAircraftMap feed="real" /></MapThemeProvider>);
  await settle();
}
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 600)); });

it("opens over Atlanta, and the nodes do not move it", async () => {
  await visit();
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/map/nodes"))).toBe(true);
  expect(window.location.hash).toContain(ATLANTA);
});

it("opens where it was left, and on a link's own view ahead of that", async () => {
  await visit();
  fireEvent.click(document.querySelector(".leaflet-control-zoom-in")!);
  await settle();
  await visit();
  expect(window.location.hash).toContain("#lat=33.7500&lon=-84.3900&z=10");

  await visit("#lat=51.5&lon=0&z=8");
  expect(window.location.hash).toContain("#lat=51.5000&lon=0.0000&z=8");
});

it("goes to the visitor's location when the arrow is pressed", async () => {
  await visit();
  fireEvent.click(screen.getByRole("button", { name: "Centre on my location" }));
  await settle();
  expect(locate).toHaveBeenCalledTimes(1);
  expect(window.location.hash).toContain("#lat=42.3600&lon=-71.0600&z=9");
});
