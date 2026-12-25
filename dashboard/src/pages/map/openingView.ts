import { readStored, writeStored } from "../../utils/storage";
import type { FeedMode } from "./feedMode";
import type { HashState } from "./useUrlHashState";

/**
 * Where the map opens.
 *
 * The public map does not fit itself to the first data. The real fleet is
 * spread from the US west coast to London, so a fit on every node landed
 * mid-Atlantic, zoomed far enough out for the server to cut the feed down to a
 * box of empty ocean (backend/services/viewport.py). It opens on the view its
 * link names, else on the last one this browser left it at, else over Atlanta,
 * where coverage is best.
 */

export interface MapView {
  lat: number;
  lon: number;
  z: number;
}

export const DEFAULT_VIEW: MapView = { lat: 33.75, lon: -84.39, z: 9 };

const STORAGE_KEY = "retina.map.view";

function storedView(): MapView | null {
  try {
    const view = JSON.parse(readStored(STORAGE_KEY) ?? "null");
    const usable = [view?.lat, view?.lon, view?.z].every(Number.isFinite) && Math.abs(view.lat) <= 90;
    return usable ? { lat: view.lat, lon: view.lon, z: view.z } : null;
  } catch {
    return null;
  }
}

/** Keeps the view for the next visit. The public map only: the others fit
 *  themselves to their fleet, and share this origin's storage. */
export function rememberView(mode: FeedMode, view: MapView): void {
  if (mode === "real") writeStored(STORAGE_KEY, JSON.stringify(view));
}

/** The view to open on, for the hash the page was opened with. */
export function openingView(mode: FeedMode, hash: Pick<HashState, "lat" | "lon" | "z">): MapView {
  const base = (mode === "real" && storedView()) || DEFAULT_VIEW;
  if (hash.lat == null || hash.lon == null) return { ...base, z: hash.z ?? base.z };
  return { lat: hash.lat, lon: hash.lon, z: hash.z ?? DEFAULT_VIEW.z };
}
