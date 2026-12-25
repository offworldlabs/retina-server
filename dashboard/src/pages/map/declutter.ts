import { ICON_SCALE_REF_ZOOM, iconZoomScale } from "./iconScale";

/** Least distance between two icons' centres, in px at the reference zoom,
 *  scaled with the icons: about one icon, which is 18 to 30 px. */
const MIN_SEPARATION_PX = 24;

/** A point in Web Mercator pixels at `zoom`. */
function project(lat: number, lon: number, zoom: number): [number, number] {
  const world = 256 * 2 ** zoom;
  const sin = Math.sin((Math.max(-85, Math.min(85, lat)) * Math.PI) / 180);
  return [
    ((lon + 180) / 360) * world,
    (0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)) * world,
  ];
}

interface Placed {
  hex: string;
  lat: number;
  lon: number;
}

/**
 * Zoomed out past the metro view, leaves out the aircraft whose icons would
 * pile onto another's, so what is drawn can be read. At the reference zoom and
 * closer everything is drawn.
 *
 * `rank` orders who keeps its place, lowest first, ties going by hex; null is
 * an aircraft with no icon, which neither takes a place nor loses one.
 */
export function declutter<T extends Placed>(
  aircraft: T[],
  zoom: number | null | undefined,
  rank: (ac: T) => number | null,
): T[] {
  if (zoom == null || zoom >= ICON_SCALE_REF_ZOOM) return aircraft;
  const gap = MIN_SEPARATION_PX * iconZoomScale(zoom);
  const ranked = aircraft
    .map((ac) => ({ ac, rank: rank(ac) }))
    .filter((r): r is { ac: T; rank: number } => r.rank !== null)
    .sort((a, b) => a.rank - b.rank || (a.ac.hex < b.ac.hex ? -1 : 1));

  // Placed icons by grid cell one gap wide, so only the cells around one are looked at.
  const cells = new Map<string, [number, number][]>();
  const dropped = new Set<T>();
  for (const { ac } of ranked) {
    const [x, y] = project(ac.lat, ac.lon, zoom);
    const cx = Math.floor(x / gap);
    const cy = Math.floor(y / gap);
    let clear = true;
    for (let i = cx - 1; i <= cx + 1 && clear; i++) {
      for (let j = cy - 1; j <= cy + 1 && clear; j++) {
        clear = !cells.get(`${i},${j}`)?.some(([px, py]) => Math.hypot(px - x, py - y) < gap);
      }
    }
    if (!clear) {
      dropped.add(ac);
      continue;
    }
    const key = `${cx},${cy}`;
    cells.set(key, [...(cells.get(key) ?? []), [x, y]]);
  }
  return dropped.size === 0 ? aircraft : aircraft.filter((ac) => !dropped.has(ac));
}
