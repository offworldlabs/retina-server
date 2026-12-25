// @ts-nocheck — gradual TS migration; will type incrementally
/* eslint-disable react-hooks/refs -- This component keeps the live feed in
   refs on purpose: fixes, smoothed positions, trails, playback history and
   the marker registry are mutated at 60 fps by the animation loop and on
   every ingest, and React re-renders on explicit ticks (trailTick per
   ingest, a 2 fps rAF tick) that read the stores as they stand. The `refs`
   rule in eslint-plugin-react-hooks 7.1 flags every such render-time read
   and every value derived from one (49 sites here) because it assumes the
   React Compiler, which this app does not use. Suppressing per line does
   not hold: the rule follows derived values, so each new use of
   selectedTrail or history would reopen it. Moving the stores into state or
   useSyncExternalStore is a redesign of the hot path, not a lint fix. */
import React, { useEffect, useRef, useState, useCallback, useMemo, memo } from "react";
import {
  MapContainer,
  TileLayer,
  Marker,
  Popup,
  Circle,
  Polygon,
  Polyline,
  useMap,
  useMapEvents,
} from "../../lib/leaflet";
import L from "leaflet";
import "./LiveAircraftMap.css";

import {
  STALE_AIRCRAFT_MS,
  GT_FEED_STALE_MS,
  POSITION_SOURCE_ARC_ONLY,
  TRAIL_SMOOTH_K,
  TRAIL_SOLVE_SIGMA_FALLBACK_M,
  SOLVE_TRAIL_MAX_POINTS,
  SOLVE_TRAIL_STITCH_MAX_POINTS,
  ARC_TOTAL_LIFE_MS,
  groundTruthKey,
} from "./constants";
import {
  applyGroundTruthFixes,
  groundTruthPruneGraceMs,
  pruneGroundTruthFixes,
  sweepStaleGroundTruthFixes,
} from "./groundTruthFixes";
import { truthClass, truthFill, truthBorder } from "./truthColor";
import { isPointInViewport, isAircraftInViewport, uncertaintyDiscRadiusM, validLatLon } from "./geo";
import {
  sampleTrailPositions,
  buildTrailSegments,
  smoothTrailPositions,
  stitchPredecessorTrail,
} from "./trails";
import {
  makeAircraftIcon,
  makeDroneIcon,
  drIconState,
  getAircraftColor,
  isDarkMultinodeSolve,
  nodeSiteIcon,
} from "./icons";
import { solveDiscCenter, solveUncertaintyRadiusM, isRingOnlyRadius } from "./uncertainty";
import { nodeLabel, groupNodesBySite, coverageLine } from "./nodeSites";
import {
  FitBounds,
  ViewportTracker,
  LocateControl,
  MapClickClear,
  InvalidateSizeOnResize,
  WorldWrap,
} from "./MapControls";
import { feedBoxOf, useAircraftFeed, useNodes, useMapAuth } from "./hooks";
import NodeOwnerControl from "./NodeOwnerControl";
import ViewportNotice from "./ViewportNotice";
import AircraftListPanel from "./AircraftListPanel";
import AircraftDetailPanel from "./AircraftDetailPanel";
import Toolbar from "./Toolbar";
import MapLegend from "./MapLegend";
import PlaybackBar from "./PlaybackBar";
import DetectionArcs from "./DetectionArcs";
import ClaimedArcs from "./ClaimedArcs";
import InBeamDiagnostic from "./InBeamDiagnostic";
import { IconScaleSync, iconZoomScale, useIconZoomScale } from "./iconScale";
import ScaledCircleMarker from "./ScaledCircleMarker";

import { api } from "../../api/client";
import { PRIVATE_DESCRIPTION } from "../../components/LocationPrivacy";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { COARSE_TABLET, PHONE } from "../../styles/breakpoints";
import { defaultFeedMode, type FeedMode } from "./feedMode";
import { withCartoKey } from "./utils/basemap";
import { TILES } from "./utils/tiles";
import { useMapPreference } from "./useMapPreference";
import { parseHash, useHashWriter, useArchiveHash, encodeLayers, decodeLayers } from "./useUrlHashState";
import { useArchiveReplay } from "./replay/useArchiveReplay";
import { useTrackAvailability } from "./replay/useTrackAvailability";
import ArchiveBar from "./ArchiveBar";
import {
  archiveAvailable,
  archiveClockMs as archiveClockOf,
  archiveEntryMs,
  archiveTrailBuffer,
  displayPose,
  isArchiveMode,
  mapNowMs,
  skipInitialFit as skipInitialFitFor,
  solveTrailTsS,
} from "./archiveDisplay";
import { releaseView, viewHeldFromHash } from "./hashHold";
import { openingView, rememberView } from "./openingView";
import { declutter } from "./declutter";
import { useKeyboardShortcuts } from "./useKeyboardShortcuts";
import { trailToCsv, trailsToBulkCsv, downloadCsv } from "./trailExport";
import { toast, copyToClipboard } from "./toast";
import { checkEmergencySquawks, resetEmergencyAlertCache } from "./emergencyAudio";
import { distanceKm } from "../../utils/geo";
import { arcNearestPoint } from "./arcErrors";
import { detectingNodeRefsFor } from "./detections";
import { ensureDebugPanes, DEBUG_PASSIVE_PANE, GT_CLICK_PANE } from "./panes";
import { touchTapCanvas } from "./touchTapCanvas";
import { usePalette } from "./useMapTheme";
import { useResolvedTheme } from "../../context/ThemeContext";

// Each theme has a basemap its colours were picked against: Positron for light,
// Voyager tinted down for dark. Voyager under the light palette reads as two
// maps at once, and Positron under the dark one is a white sheet behind navy
// panels. The cycle in the toolbar can still take you anywhere, including OSM.
const DEFAULT_BASEMAP = { dark: "voyager", light: "positron" };
import { reconcileAdsbPairs, snapTrack, sweepStaleRadar } from "./trackStores";
import StatsOverlay from "./StatsOverlay";
import ShortcutHelp from "./ShortcutHelp";

// Fix default icon paths
delete L.Icon.Default.prototype._getIconUrl;
L.Icon.Default.mergeOptions({
  iconRetinaUrl:
    "https://unpkg.com/leaflet@1.9.4/dist/images/marker-icon-2x.png",
  iconUrl: "https://unpkg.com/leaflet@1.9.4/dist/images/marker-icon.png",
  shadowUrl: "https://unpkg.com/leaflet@1.9.4/dist/images/marker-shadow.png",
});

/* ── GroundTruthCanvasLayer: renders all truth-only dots on a single <canvas> element.
      With 500+ objects, React-managed SVG CircleMarkers cause severe lag on every
      WS update (~1Hz). L.canvas() draws everything in one canvas tile — O(1) DOM.
      This is the ONE canvas that keeps pointer events (see map/panes.ts) — its
      dots carry the only canvas click handlers on the map. ── */
const _gtCanvas = typeof window !== "undefined" ? touchTapCanvas({ padding: 0.5, pane: GT_CLICK_PANE }) : null;

// How far outside a dot a finger's tap still lands on it. A plane's dot is
// 21px across at the reference zoom (radius 9 and half its 3px stroke), under
// half the 44px a fingertip hits without aiming; 12px takes it to 45px.
// Zoomed out the dots shrink and crowd; the reach stays at a finger's width
// rather than growing as they shrink, and a tap several dots reach goes to
// the one under the finger, or else the nearest (touchTapCanvas.ts).
const TOUCH_TAP_TOLERANCE_PX = 12;

/** Leaflet's hit tolerance for `renderer`: a finger's reach on a phone or a
 *  tablet driven by touch, and its own 0 everywhere else, so a mouse picks
 *  exactly the dot under the pointer. Leaflet reads it on every hit test
 *  (Path._clickTolerance), so a turn of the device or a change of pointer
 *  applies from the next tap. */
function useTouchTapTolerance(renderer) {
  const touch = useMediaQuery(COARSE_TABLET);
  useEffect(() => {
    if (renderer) renderer.options.tolerance = touch ? TOUCH_TAP_TOLERANCE_PX : 0;
  }, [renderer, touch]);
}

const GroundTruthCanvasLayer = memo(function GroundTruthCanvasLayer({ aircraft, onSelect, selectedHex }) {
  const palette = usePalette();
  const map = useMap();
  // Zoom-aware dot size (map/iconScale).  A canvas dot has no CSS to read,
  // so the multiplier is applied to radius and stroke right here; holding
  // it as state (not reading getZoom in the effect) is what makes a zoom
  // re-style the dots at once instead of on the next aircraft update.
  const scale = useIconZoomScale();
  const markerMapRef = useRef(new Map()); // hex → L.circleMarker — incremental diff
  const onSelectRef  = useRef(onSelect);
  useEffect(() => { onSelectRef.current = onSelect; }, [onSelect]);

  useEffect(() => {
    ensureDebugPanes(map);
    const markerMap = markerMapRef.current;
    const seen = new Set();

    for (const ac of aircraft) {
      seen.add(ac.hex);
      // Four plain-aircraft classes — simulated vs live-feed, with vs without
      // a transponder — plus anomalous and drone, resolved in one place
      // (map/truthColor) so the legend, the list and the Physics tab agree
      // with the dot.  A dark dot is one the radar must find on its own; a
      // teal one is a real aircraft the synthetic nodes are echoing.
      const cls     = truthClass(ac);
      const isAnom  = cls === "anomalous";
      const isDrone = cls === "drone";
      const isSel   = ac.hex === selectedHex;
      const color   = truthFill(cls, palette);
      const border  = truthBorder(cls, isSel, palette);
      const baseR   = isDrone ? 6 : isAnom ? 8 : 9;
      const radius  = (isSel ? baseR + 4 : baseR) * scale;
      // The stroke is heavy by design (it carries selection), so it thins
      // with the dot — floored at 1 px so it never disappears.
      const weight  = Math.max(1, (isSel ? 4 : 3) * scale);

      let m = markerMap.get(ac.hex);
      if (!m) {
        m = L.circleMarker([ac.lat, ac.lon], {
          renderer: _gtCanvas,
          // Without this, the click also fires the map's click handler
          // (MapClickClear), which deselects in the same React batch — the
          // dot appeared dead even when the hit test found it.
          bubblingMouseEvents: false,
          radius,
          color: border,
          weight,
          fillColor: color,
          fillOpacity: 0.7,
        });
        m.on("click", () => onSelectRef.current(ac.hex));
        m.addTo(map);
        markerMap.set(ac.hex, m);
      } else {
        m.setLatLng([ac.lat, ac.lon]);
        m.setStyle({ color: border, fillColor: color, weight });
        if (m.options.radius !== radius) m.setRadius(radius);
      }
    }

    // Remove markers for aircraft that left the list
    for (const [hex, m] of markerMap) {
      if (!seen.has(hex)) {
        m.remove();
        markerMap.delete(hex);
      }
    }
  }, [aircraft, map, selectedHex, palette, scale]);

  // Full cleanup on unmount
  useEffect(() => {
    const markerMap = markerMapRef.current;
    return () => {
      for (const m of markerMap.values()) m.remove();
      markerMap.clear();
    };
  }, [map]);

  return null;
});

/* ── MatchedGroundTruthLayer: shows GT positions for radar-matched aircraft + error line.
      Renders as imperative L.circleMarker (GT dot) + L.polyline (error vector) on a
      single canvas.  Updated at 4Hz from smoothRef for dead-reckoned positions.
      Purely visual — everything renders non-interactive in the passive pane so
      it can't swallow clicks aimed at the GT dots underneath; the km label is a
      permanent tooltip since there is no hover target anymore. ── */
const _mgCanvas = typeof window !== "undefined" ? L.canvas({ padding: 0.5, pane: DEBUG_PASSIVE_PANE }) : null;

// Ref-driven like DetectionArcs: data is read INSIDE the tick, so the effect
// mounts once instead of keying on the 2 Hz radarAircraft array identity —
// which tore down and recreated every dot and line twice a second.
const MatchedGroundTruthLayer = memo(function MatchedGroundTruthLayer({ radarAircraftRef, groundTruthRef, smoothRef, nodesByRefRef }) {
  const { NODE, TRUTH } = usePalette();
  const map = useMap();
  const markersRef = useRef(new Map());  // gtHex → { dot: L.circleMarker, line: L.polyline | null (arc-only track with no arc this frame) }

  useEffect(() => {
    ensureDebugPanes(map);
    const markers = markersRef.current;

    const tick = () => {
      const gt = groundTruthRef.current;
      const seen = new Set();
      // Zoom-aware dot size (map/iconScale), read once per tick — this
      // layer has no React render to hand it a prop.  Applied only when
      // the zoom moved it, so a steady map costs nothing extra per dot.
      const scale = iconZoomScale(map.getZoom());
      const dotRadius = 5 * scale;
      const dotWeight = Math.max(1, 2 * scale);

      for (const ac of radarAircraftRef.current || []) {
        const gtHex = ac.ground_truth_hex;
        if (!gtHex) continue;
        const gtTrail = gt[gtHex];
        if (!Array.isArray(gtTrail) || gtTrail.length === 0) continue;

        // GT position from smoothRef (dead-reckoned at 60fps) if available, else raw
        const smooth = smoothRef.current[groundTruthKey(gtHex)];
        let gtLat, gtLon;
        if (smooth) {
          gtLat = smooth.lat;
          gtLon = smooth.lon;
        } else {
          const last = gtTrail[gtTrail.length - 1];
          gtLat = last[0];
          gtLon = last[1];
        }

        // Radar position from smoothRef
        const radarSmooth = smoothRef.current[ac.hex];
        let rLat = radarSmooth ? radarSmooth.lat : ac.lat;
        let rLon = radarSmooth ? radarSmooth.lon : ac.lon;

        if (!validLatLon(gtLat, gtLon) || !validLatLon(rLat, rLon)) continue;

        // Arc-only tracks: their lat/lon is the arc MIDPOINT — a convention,
        // not an estimate — so the honest error vector runs from GT to the
        // nearest point of the measured locus, not to the midpoint.
        let errKm;
        let hasAnchor = true;
        if (ac.position_source === POSITION_SOURCE_ARC_ONLY) {
          const near = arcNearestPoint(
            ac, nodesByRefRef?.current?.[ac.node_ref], gtLat, gtLon,
          );
          if (near) {
            rLat = near.lat;
            rLon = near.lon;
            errKm = near.distKm;
          } else {
            // No arc geometry this frame (beam-gate suppression keeps the
            // track entry but withholds its arc).  The arc is an arc-only
            // track's ONLY map presence — it gets no plane marker — so the
            // midpoint fallback drew a dashed error line ending at empty
            // ground.  Keep the GT dot; there is nothing honest for a line
            // to end at, so no line.
            hasAnchor = false;
          }
        }
        if (errKm == null) errKm = distanceKm(gtLat, gtLon, rLat, rLon);
        const label = `${errKm.toFixed(1)} km`;

        const makeLine = () => {
          const line = L.polyline([[gtLat, gtLon], [rLat, rLon]], {
            renderer: _mgCanvas,
            interactive: false,
            color: NODE,
            weight: 1.5,
            opacity: 0.6,
            dashArray: "3 4",
          });
          line.bindTooltip(label, { permanent: true, direction: "center", className: "radar3-error-label" });
          return line;
        };

        seen.add(gtHex);
        let entry = markers.get(gtHex);
        if (!entry) {
          const dot = L.circleMarker([gtLat, gtLon], {
            renderer: _mgCanvas,
            interactive: false,
            radius: dotRadius,
            color: TRUTH,
            weight: dotWeight,
            fillColor: TRUTH,
            fillOpacity: 0.8,
          });
          dot.addTo(map);
          const line = hasAnchor ? makeLine() : null;
          line?.addTo(map);
          entry = { dot, line };
          markers.set(gtHex, entry);
        } else {
          entry.dot.setLatLng([gtLat, gtLon]);
          if (entry.dot.options.radius !== dotRadius) {
            entry.dot.setRadius(dotRadius);
            entry.dot.setStyle({ weight: dotWeight });
          }
          if (!hasAnchor) {
            // Anchor lost since last tick — drop the line rather than leave
            // it pointing at ground.
            entry.line?.remove();
            entry.line = null;
          } else if (!entry.line) {
            entry.line = makeLine();
            entry.line.addTo(map);
          } else {
            entry.line.setLatLngs([[gtLat, gtLon], [rLat, rLon]]);
            entry.line.setTooltipContent(label);
            // A permanent tooltip is positioned once at open — walk it along
            // with the line's midpoint or it stays where the line first drew.
            entry.line.getTooltip()?.setLatLng([(gtLat + rLat) / 2, (gtLon + rLon) / 2]);
          }
        }
      }

      // Remove markers for aircraft no longer matched
      for (const [hex, entry] of markers) {
        if (!seen.has(hex)) {
          entry.dot.remove();
          entry.line?.remove();
          markers.delete(hex);
        }
      }
    };

    tick();
    const intervalId = setInterval(tick, 250);
    return () => {
      clearInterval(intervalId);
      for (const entry of markers.values()) {
        entry.dot.remove();
        entry.line?.remove();
      }
      markers.clear();
    };
  }, [map, radarAircraftRef, groundTruthRef, smoothRef, nodesByRefRef, NODE, TRUTH]);

  return null;
});

/* ── MlatVerificationLayer: shows multinode (MLAT) solver positions vs ground-truth.

      The verification payload reports (truth, solver) coordinates frozen at
      the solver's capture timestamp — anywhere from 5 to 60 s old by the
      time we render. Drawing those raw lat/lons would leave the magenta
      dot trailing behind the live cyan ADS-B circle by minutes-of-arc
      worth of aircraft motion (≈ 2-10 km for typical jets), even though
      the underlying error magnitude is tiny.

      Fix: translate the (truth, solver) pair forward to "now" by anchoring
      the truth point to the live ADS-B position from `smoothRef` and
      shifting the solver point by the same vector. The error vector itself
      is preserved — only its frame of reference moves — so the magenta dot
      sits on top of the cyan circle and the dashed line shows the actual
      solver-vs-truth offset at the current aircraft location. ── */
const _mlatCanvas = typeof window !== "undefined" ? L.canvas({ padding: 0.5, pane: DEBUG_PASSIVE_PANE }) : null;

const MlatVerificationLayer = memo(function MlatVerificationLayer({ groundTruthRef, smoothRef }) {
  const { MLAT, MLAT_VECTOR } = usePalette();
  const map = useMap();
  const markersRef = useRef(new Map());
  // Tracks fetched from the verification API. Mutable so the render tick
  // can read it without re-running the polling effect.
  const tracksRef = useRef([]);

  // Poll the verification API on its own cadence (the data itself only
  // refreshes server-side every ~30 s).
  useEffect(() => {
    const ACTIVE_POLL_MS = 15000;
    const IDLE_POLL_MS = 60000;
    let cancelled = false;
    let timerId = null;

    const scheduleNext = (delayMs) => {
      if (cancelled) return;
      timerId = window.setTimeout(() => {
        refresh();
      }, delayMs);
    };

    const refresh = async () => {
      let nextDelayMs = ACTIVE_POLL_MS;
      try {
        const data = await api.mlatVerification();
        if (cancelled) return;
        if (!data) {
          nextDelayMs = IDLE_POLL_MS;
          return;
        }
        tracksRef.current = data.tracks || [];
        nextDelayMs = (data.n_matched || 0) > 0 ? ACTIVE_POLL_MS : IDLE_POLL_MS;
      } catch {
        nextDelayMs = IDLE_POLL_MS;
      } finally {
        scheduleNext(nextDelayMs);
      }
    };

    refresh();
    return () => {
      cancelled = true;
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
    };
  }, []);

  // Re-anchor marker positions to live truth on a fast tick so the magenta
  // dot stays glued to the cyan circle as the aircraft moves between API
  // refreshes.
  useEffect(() => {
    ensureDebugPanes(map);
    const markers = markersRef.current;

    const tick = () => {
      const seen = new Set();
      const tracks = tracksRef.current;
      // Zoom-aware dot size, same arrangement as MatchedGroundTruthLayer.
      const scale = iconZoomScale(map.getZoom());
      const dotRadius = 4 * scale;
      const dotWeight = Math.max(1, 2 * scale);

      for (const t of tracks) {
        if (!validLatLon(t.truth_lat, t.truth_lon) || !validLatLon(t.solver_lat, t.solver_lon)) continue;
        const hex = t.truth_hex;
        if (!hex) continue;

        // Live truth position: prefer the smoothed value, fall back to the
        // most recent raw trail point. Skip if we have neither — the
        // verification payload alone isn't enough to render aligned.
        let liveLat;
        let liveLon;
        const smooth = smoothRef?.current?.[groundTruthKey(hex)];
        if (smooth) {
          liveLat = smooth.lat;
          liveLon = smooth.lon;
        } else {
          const trail = groundTruthRef?.current?.[hex];
          if (Array.isArray(trail) && trail.length) {
            const last = trail[trail.length - 1];
            liveLat = last[0];
            liveLon = last[1];
          }
        }
        if (liveLat == null || liveLon == null) continue;

        // Translate the (truth, solver) pair forward by (now - solve_ts).
        // The dr_truth coincides with where ADS-B says the aircraft is now;
        // dr_solver is offset by the original solve-time error vector, so
        // the dashed line still represents the real position error.
        const drTruthLat = liveLat;
        const drTruthLon = liveLon;
        const drSolverLat = liveLat + (t.solver_lat - t.truth_lat);
        const drSolverLon = liveLon + (t.solver_lon - t.truth_lon);

        const id = t.solve_key;
        seen.add(id);

        let entry = markers.get(id);
        if (!entry) {
          const dot = L.circleMarker([drTruthLat, drTruthLon], {
            renderer: _mlatCanvas,
            interactive: false,
            radius: dotRadius,
            color: MLAT,
            weight: dotWeight,
            fillColor: MLAT,
            fillOpacity: 0.85,
          });
          const line = L.polyline(
            [[drTruthLat, drTruthLon], [drSolverLat, drSolverLon]],
            { renderer: _mlatCanvas, interactive: false, color: MLAT_VECTOR, weight: 1.5, opacity: 0.7, dashArray: "3 4" },
          );
          line.bindTooltip(
            `${t.position_error_km.toFixed(1)} km`,
            { permanent: true, direction: "center", className: "radar3-error-label" },
          );
          dot.addTo(map);
          line.addTo(map);
          entry = { dot, line };
          markers.set(id, entry);
        } else {
          entry.dot.setLatLng([drTruthLat, drTruthLon]);
          if (entry.dot.options.radius !== dotRadius) {
            entry.dot.setRadius(dotRadius);
            entry.dot.setStyle({ weight: dotWeight });
          }
          entry.line.setLatLngs([[drTruthLat, drTruthLon], [drSolverLat, drSolverLon]]);
          entry.line.setTooltipContent(`${t.position_error_km.toFixed(1)} km`);
          entry.line.getTooltip()?.setLatLng([
            (drTruthLat + drSolverLat) / 2, (drTruthLon + drSolverLon) / 2,
          ]);
        }
      }

      // Remove markers whose solve_key is no longer in the payload.
      for (const [id, entry] of markers) {
        if (!seen.has(id)) {
          entry.dot.remove();
          entry.line.remove();
          markers.delete(id);
        }
      }
    };

    tick();
    const intervalId = setInterval(tick, 250);
    return () => {
      clearInterval(intervalId);
      for (const entry of markers.values()) {
        entry.dot.remove();
        entry.line.remove();
      }
      markers.clear();
    };
  }, [map, groundTruthRef, smoothRef, MLAT, MLAT_VECTOR]);

  return null;
});

/** Whether an aircraft is drawn as an icon at all: not one with no position,
 *  nor one whose position is a lone node's estimate (see where they are drawn). */
function hasIcon(ac) {
  return validLatLon(ac.lat, ac.lon)
    && ac.position_source !== POSITION_SOURCE_ARC_ONLY
    && ac.position_source !== "solver_single_node";
}

/* ── AircraftMarker: memoized with custom comparator — only re-renders on visual changes
      (selection, labels, callsign, altitude band, type).  lat/lon/track/gs are updated
      imperatively at 60fps via markerRegistry → marker.setLatLng() in the RAF loop,
      completely bypassing React reconcile. ── */
const AircraftMarker = memo(function AircraftMarker({ ac, isSelected, isStale, showLabels, colorByAlt, onSelect, markerRegistry }) {
  // Subscribing to the palette here is what makes a theme switch reach the
  // icons.  makeAircraftIcon reads the active palette when it is CALLED, and
  // the memo below deliberately ignores everything but the fields that change
  // an icon — so without this the markers already on the map kept the old
  // theme's colours until something unrelated invalidated them.  A context
  // change re-renders its consumers whatever the memo comparator says, which
  // is precisely the escape hatch this needs.
  const palette = usePalette();
  const altBand = Math.floor((ac.alt_baro ?? 0) / 5000);
  const markerRef = useRef(null);

  // Register/unregister in the parent's imperative registry so the RAF loop can
  // call marker.setLatLng() at 60fps without going through React state.
  useEffect(() => {
    const m = markerRef.current;
    if (m) markerRegistry.set(ac.hex, m);
    return () => { markerRegistry.delete(ac.hex); };
  }, [ac.hex, markerRegistry]);

  const icon = useMemo(
    () => ac.target_class === "drone"
      ? makeDroneIcon(ac, showLabels, isSelected)
      : makeAircraftIcon(ac, showLabels, isSelected, colorByAlt, isStale),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [ac.hex, isSelected, isStale, showLabels, colorByAlt, ac.flight, ac.target_class, altBand, ac.position_source, ac.adsb_assisted, palette],
  );
  const handlers = useMemo(() => ({ click: () => onSelect(ac.hex) }), [ac.hex, onSelect]);
  return <Marker ref={markerRef} position={[ac.lat, ac.lon]} icon={icon} eventHandlers={handlers} />;
}, (prev, next) =>
  // Skip re-render when ONLY position/velocity changed — those are patched live
  // by the RAF loop via marker.setLatLng() without touching React at all.
  prev.isSelected === next.isSelected &&
  // isStale swaps the icon between the solid and the degraded "stale solve"
  // rendering, so it has to defeat the memo like isSelected does.  It flips at
  // most twice per solve gap, not per frame.
  prev.isStale === next.isStale &&
  prev.showLabels === next.showLabels &&
  prev.colorByAlt === next.colorByAlt &&
  prev.ac.hex === next.ac.hex &&
  prev.ac.flight === next.ac.flight &&
  prev.ac.target_class === next.ac.target_class &&
  Math.floor((prev.ac.alt_baro ?? 0) / 5000) === Math.floor((next.ac.alt_baro ?? 0) / 5000) &&
  // position_source and adsb_assisted drive the icon COLOUR
  // (getAircraftColor), and a track can change either mid-flight — a claimed
  // aircraft picking up a second node becomes a multinode solve and vice
  // versa, and a multinode solve loses its transponder tag when the ADS-B
  // feed drops it (cyan → violet).  Without these the icon kept its old
  // colour until some unrelated key (callsign, altitude band, selection)
  // happened to change.  Both are stable per track in the common case, so
  // they cost no extra re-renders in steady state.
  prev.ac.position_source === next.ac.position_source &&
  prev.ac.adsb_assisted === next.ac.adsb_assisted &&
  prev.onSelect === next.onSelect
);

/* ── AircraftTrailsLayer: imperative L.polyline per visible aircraft.
      Updated at 2 Hz so 100+ trails stay cheap; uses a single L.canvas
      renderer so all trails draw on one canvas tile instead of N <path>
      elements.  Skips the selected aircraft (its prominent trail is rendered
      separately by the existing selectedTrail block).

      Two substrates, picked per track by lane:

      - DARK multinode solves draw solveTrailsRef — the solve-epoch positions
        (solve_lat/solve_lon) — under a centred moving average
        (map/trails.ts smoothTrailPositions, TRAIL_SMOOTH_K).  That buffer has
        neither the backend's dead-reckoning sawtooth nor the 0.55 s glide
        hook in it, so the drawn line is the solver's own path with its
        scatter averaged down ~3x.  The newest floor(k/2) solves cannot be
        centred yet: they continue DASHED to the live icon, which is both
        honest about their being un-averaged and covers the ~1.2 s of lag.
      - Everything else keeps frontendTrailsRef, the 2 Hz sample of the icon's
        glide path.  An arc-only track has no other source at all (its backend
        recent_positions stays at one point), and single-node positions get
        WORSE under a centred window — the capture measured deviation p90
        8 m → 16 m, because the arc midpoint teleports along the locus and the
        average smears across the jumps instead of following them.
      A dark track with no usable solve buffer yet (no solve_lat from an older
      backend, or a fresh key) falls back to the 2 Hz path rather than
      vanishing. ── */
const _trailsCanvas = typeof window !== "undefined" ? L.canvas({ padding: 0.5, pane: DEBUG_PASSIVE_PANE }) : null;

/** Dash pattern for an un-averaged / estimated trail segment — the same
 *  pattern the arc-only selected trail uses, for the same reason: the line is
 *  a weaker claim than a solid one. */
const TRAIL_DASH = "5 7";

/**
 * Smoothed polyline for one dark track, memoised per hex on the buffer's
 * identity.  The 2 Hz tick would otherwise re-average every buffer on every
 * tick; the 1–3 s dark solve cadence means most ticks change nothing.  The
 * version is length AND newest timestamp because the buffer is capped at
 * SOLVE_TRAIL_MAX_POINTS — once saturated, length alone stops changing.
 */
function cachedSmoothedTrail(cache, hex: string, buf) {
  const version = `${buf.length}:${buf[buf.length - 1][2]}`;
  const hit = cache.get(hex);
  if (hit && hit.version === version) return hit;
  const entry = { version, ...smoothTrailPositions(buf, { k: TRAIL_SMOOTH_K, sigmaFallbackM: TRAIL_SOLVE_SIGMA_FALLBACK_M }) };
  cache.set(hex, entry);
  return entry;
}

// Ref-driven (see MatchedGroundTruthLayer): keying the effect on the 2 Hz
// visibleAircraft array identity destroyed and rebuilt every polyline twice a
// second, and the 500 ms interval below essentially never fired twice.
const AircraftTrailsLayer = memo(function AircraftTrailsLayer({ visibleAircraftRef, frontendTrailsRef, solveTrailsRef, smoothRef, selectedHex }) {
  // TRAIL, not WARN: these run under every icon in view, and in the altitude
  // colouring two of the bands are amber's neighbours (mapPalette.ts, TRAIL).
  // The selected track's trail keeps WARN — one track, drawn heavier, in the
  // same amber as its selection ring.
  const { TRAIL } = usePalette();
  const map = useMap();
  const linesRef = useRef(new Map()); // hex → L.polyline (solid body)
  const headsRef = useRef(new Map()); // hex → L.polyline (dashed un-averaged head)
  const smoothCacheRef = useRef(new Map()); // hex → { version, smoothed, head }

  useEffect(() => {
    ensureDebugPanes(map);
    const lines = linesRef.current;
    const heads = headsRef.current;
    const smoothCache = smoothCacheRef.current;
    const style = (dashed: boolean) => ({
      renderer: _trailsCanvas,
      interactive: false,
      color: TRAIL,
      weight: 1.2,
      opacity: dashed ? 0.35 : 0.5,
      lineCap: "round" as const,
      lineJoin: "round" as const,
      dashArray: dashed ? TRAIL_DASH : undefined,
    });
    const upsert = (store, hex: string, positions, dashed: boolean) => {
      const line = store.get(hex);
      if (line) { line.setLatLngs(positions); return; }
      const created = L.polyline(positions, style(dashed));
      created.addTo(map);
      store.set(hex, created);
    };
    const tick = () => {
      const trails = frontendTrailsRef.current || {};
      const solves = solveTrailsRef.current || {};
      const seen = new Set();
      const headSeen = new Set();
      for (const ac of visibleAircraftRef.current || []) {
        if (!ac.hex || ac.hex === selectedHex) continue;
        const solveBuf = isDarkMultinodeSolve(ac) ? solves[ac.hex] : null;
        if (solveBuf && solveBuf.length >= 2) {
          const { smoothed, head } = cachedSmoothedTrail(smoothCache, ac.hex, solveBuf);
          if (smoothed.length >= 2) {
            seen.add(ac.hex);
            upsert(lines, ac.hex, smoothed, false);
          }
          // Dashed continuation: last averaged point → the un-centreable
          // solves → wherever the icon is being drawn right now.
          const sm = smoothRef.current?.[ac.hex];
          const tail = [
            ...(smoothed.length ? [smoothed[smoothed.length - 1]] : []),
            ...head,
            ...(sm ? [[sm.lat, sm.lon]] : []),
          ];
          if (tail.length >= 2) {
            headSeen.add(ac.hex);
            upsert(heads, ac.hex, tail, true);
          }
          continue;
        }
        const buf = trails[ac.hex];
        if (!buf || buf.length < 2) continue;
        seen.add(ac.hex);
        upsert(lines, ac.hex, buf.map((p) => [p[0], p[1]]), false);
      }
      // Remove trails for aircraft no longer in viewport / selected.
      for (const [hex, line] of lines) {
        if (!seen.has(hex)) { line.remove(); lines.delete(hex); }
      }
      for (const [hex, line] of heads) {
        if (!headSeen.has(hex)) { line.remove(); heads.delete(hex); }
      }
      // The memo cache is pruned against BOTH sets, not against `lines`: a
      // buffer too short to average yet draws only a dashed head, so keying
      // the prune off the solid line would leak one entry per dark key that
      // never reached three solves — and dark keys churn at several a minute.
      for (const hex of smoothCache.keys()) {
        if (!seen.has(hex) && !headSeen.has(hex)) smoothCache.delete(hex);
      }
    };
    tick();
    const id = setInterval(tick, 500);
    return () => {
      clearInterval(id);
      for (const line of lines.values()) line.remove();
      lines.clear();
      for (const line of heads.values()) line.remove();
      heads.clear();
      smoothCache.clear();
    };
  }, [map, visibleAircraftRef, frontendTrailsRef, solveTrailsRef, smoothRef, selectedHex, TRAIL]);

  return null;
});

/* ── SolveUncertaintyLayer: one soft L.circle per visible multi-node solve,
      radius = the calibrated 68% position-confidence radius of the LAST SOLVE
      (map/uncertainty.ts), centred on where that solve was (solveDiscCenter →
      the feed's solve_lat/solve_lon).  Neither moves nor grows until the next
      solve lands: the icon dead-reckons out of the disc, and that separation
      is the extrapolation made visible.

      `clockRef` holds the archive clock in archive replay (null live), so the
      icon gate below ages a replayed solve against the replay instant.

      68%, not 95%, since 2026-09-06: dark solve error is heavy-tailed, so a
      95% ring on a GOOD solve is ~8x its median error and a viewport of them
      is a wash.  The 95% figure stays in the detail panel.

      Two renderings, one threshold (UNCERTAINTY_RING_ONLY_ABOVE_M): a normal
      solve gets the soft filled disc, and anything above 3 km — a degenerate
      solve, or a dark n=2 fix whose floor alone is 2.1 km — gets a dashed
      hairline OUTLINE with no fill.  It still says where the aircraft might
      be, without painting over the solves that are worth reading.

      Same shape as AircraftTrailsLayer: one shared L.canvas renderer in the
      passive pane, ref-driven so the 2 Hz display array does not tear the
      circles down and rebuild them twice a second, updated on a 500 ms tick.

      Shown and hidden with the icon (drIconState): drawn whenever an icon is
      drawn, degraded "stale solve" icons included, and dropped when the icon
      is.  A disc with no plane anywhere near it reads as a phantom target; a
      stale plane with no disc hides the one number that says how little the
      position is worth.
      ── */
const _uncertaintyCanvas = typeof window !== "undefined" ? L.canvas({ padding: 0.5, pane: DEBUG_PASSIVE_PANE }) : null;

const SolveUncertaintyLayer = memo(function SolveUncertaintyLayer({ visibleAircraftRef, colorByAlt, selectedHexRef, clockRef }) {
  const map = useMap();
  const circlesRef = useRef(new Map()); // hex → L.circle

  useEffect(() => {
    ensureDebugPanes(map);
    const circles = circlesRef.current;
    const tick = () => {
      const markerNow = mapNowMs(clockRef?.current);
      const live = new Set();
      for (const ac of visibleAircraftRef.current || []) {
        if (!ac.hex) continue;
        if (ac.position_source !== "multinode_solve") continue;
        if (!validLatLon(ac.lat, ac.lon)) continue;
        // Ref, not a prop: keying this effect on selectedHex would tear every
        // disc down and rebuild it on each selection change.
        if (drIconState(ac, markerNow, ac.hex === selectedHexRef?.current) === "hidden") continue;
        const radius = solveUncertaintyRadiusM(ac);
        // 0 = the feed never stated a sigma for this solve; draw nothing
        // rather than assert a precision it did not promise.
        if (radius <= 0) continue;
        // Solve epoch, not the icon: an older backend without solve_lat/lon
        // falls back to the dead-reckoned position inside the helper.
        const center = solveDiscCenter(ac);
        if (!center) continue;
        live.add(ac.hex);
        // Same colour rule as the icon, including the colour-by-altitude toggle.
        const color = getAircraftColor(ac, colorByAlt);
        // A big ring is drawn as an outline; a normal one keeps the fill.
        const ringOnly = isRingOnlyRadius(radius);
        const shapeStyle = ringOnly
          ? { fillOpacity: 0, weight: 1, opacity: 0.7, dashArray: "4 5" }
          : // Fill strong enough to read against the light basemap: a 0.10
            // fill was invisible at the 10-20 px radii a typical solve draws.
            { fillOpacity: 0.28, weight: 1.5, opacity: 0.8, dashArray: undefined };
        let circle = circles.get(ac.hex);
        if (circle) {
          circle.setLatLng(center);
          circle.setRadius(radius);
          // Lane colour can flip mid-flight (a solve gaining or losing its
          // transponder tag), and a re-solve can cross the ring-only
          // threshold in either direction — keep both in step with the icon.
          const wasRingOnly = circle.options.fillOpacity === 0;
          if (circle.options.color !== color || wasRingOnly !== ringOnly) {
            circle.setStyle({ color, fillColor: color, ...shapeStyle });
          }
        } else {
          circle = L.circle(center, {
            radius,
            renderer: _uncertaintyCanvas,
            interactive: false,
            color,
            fillColor: color,
            ...shapeStyle,
          });
          circle.addTo(map);
          circles.set(ac.hex, circle);
        }
      }
      // Drop discs for aircraft that left the viewport, lost their solve, or
      // whose icon is now hidden.
      for (const [hex, circle] of circles) {
        if (!live.has(hex)) {
          circle.remove();
          circles.delete(hex);
        }
      }
    };
    tick();
    const id = setInterval(tick, 500);
    return () => {
      clearInterval(id);
      for (const circle of circles.values()) circle.remove();
      circles.clear();
    };
  }, [map, visibleAircraftRef, colorByAlt, selectedHexRef, clockRef]);

  return null;
});

/* ── BasemapLayer: TileLayer with bounded retry on tile load failure.

      Leaflet does not retry a failed tile.  A single 429 or timeout from the
      basemap CDN (Carto's free tier is rate-limited) leaves that square blank
      *permanently* — until something else forces a redraw — which is what
      "sections of the map don't render" looks like.  Retrying with backoff
      recovers the transient case, which is nearly all of it.

      TILE_MAX_RETRIES is deliberately small: if the CDN is genuinely down,
      hammering it makes the rate limiting worse, not better. ── */
const TILE_MAX_RETRIES = 3;
const TILE_RETRY_BASE_MS = 400;

const BasemapLayer = memo(function BasemapLayer({ url }) {
  const retriesRef = useRef(new Map()); // tile src → attempts so far

  const handlers = useMemo(
    () => ({
      tileerror: (e) => {
        const tile = e.tile;
        if (!tile) return;
        // Strip any cache-buster we added so the retry count keys off the
        // real tile identity rather than growing a new entry per attempt.
        const baseSrc = (tile.src || "").split("#tfretry=")[0];
        if (!baseSrc) return;
        const attempts = retriesRef.current.get(baseSrc) ?? 0;
        if (attempts >= TILE_MAX_RETRIES) return;
        retriesRef.current.set(baseSrc, attempts + 1);
        // Exponential backoff. The fragment forces the browser to re-request
        // rather than serve the cached failure, without altering the path the
        // CDN sees.
        setTimeout(() => {
          tile.src = `${baseSrc}#tfretry=${attempts + 1}`;
        }, TILE_RETRY_BASE_MS * 2 ** attempts);
      },
      // Bound the map: without this, a long session panning a large area
      // accumulates one entry per tile ever loaded.
      tileload: (e) => {
        const baseSrc = (e.tile?.src || "").split("#tfretry=")[0];
        if (baseSrc) retriesRef.current.delete(baseSrc);
      },
    }),
    [],
  );

  // Both Carto and OSM require attribution under their terms of use; the map
  // previously suppressed the control entirely.
  const attribution = url.includes("openstreetmap.org")
    ? '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
    : '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> &copy; <a href="https://carto.com/attributions">CARTO</a>';

  return (
    <TileLayer
      url={url}
      attribution={attribution}
      eventHandlers={handlers}
      // keepBuffer 4 (default 2): a fast pan otherwise evicts tiles just
      // outside the viewport that are about to be needed again, so they have
      // to be re-fetched — visible as a band of missing map behind the drag.
      keepBuffer={4}
      // Don't request intermediate zoom levels mid-pinch; they are discarded
      // on arrival and only compete for the CDN's rate limit.
      updateWhenZooming={false}
    />
  );
});

/* ── NodeMarkersLayer: one marker per receive SITE, not per node.
      Co-located receivers are published at exactly equal coordinates on
      purpose — they share one fuzz offset so the pair leaks one sample of its
      position instead of two (backend/services/node_sites.py).  A marker per
      node therefore stacked two identical glyphs and two identical
      uncertainty discs on one point: the lower node could not be clicked at
      all, and the doubled fill made a shared site look MORE precisely located
      than a lone one.  A shared site's glyph has its disc cut into one slice
      per node instead (nodeSiteIcon), and the popup lists each node at the
      site.

      Background reason for the two glyph kinds: 914 DOM divs with drop-shadow
      filters caused severe pan/zoom jank, so the bulk synthetic fleet stays on
      cheap SVG circles in a single overlay.  But a real node is the one the
      user is actually tracking, and a 5 px disc was getting lost under nearby
      aircraft icons — so it gets the larger glowing divIcon (a handful of DOM
      nodes is fine).  A site counts as synthetic only when every node at it
      is: one real receiver there means the site is real. ── */
const NodeMarkersLayer = memo(function NodeMarkersLayer({ visibleNodes, onSelectNode, selectedNodeRef }) {
  const { NODE } = usePalette();
  // Grouped once per node refresh, not per selection: selectedNodeRef only
  // flips a Show/Hide label inside a popup, and it changes on every click, so
  // without this the whole fleet would be re-grouped for each one.
  const sites = useMemo(() => groupNodesBySite(visibleNodes), [visibleNodes]);
  return sites.map((site) => {
    const multi = site.nodes.length > 1;
    // Every published rx coordinate is displaced by the backend; the disc is
    // how the map admits it, at the radius the feed itself declares.  One per
    // site — the members share the coordinate and therefore the disc, and two
    // stacked fills would read as a tighter answer than either node gave.
    // Not special-cased by node kind — a synthetic node that ever carries the
    // field gets one too, because the disclosure follows the data.
    const discRadiusM = uncertaintyDiscRadiusM(site.location_uncertainty_km);
    // A soft blob, not a ring: a crisp edge would read as a surveyed
    // boundary, and the true receiver is no likelier just inside the rim than
    // at the centre.  The blur is a CSS filter (screen-space, so the edge
    // stays soft at every zoom — a geographic blur would vanish when 3 km is
    // sub-pixel).  interactive={false} leaves clicks to the glyph on top,
    // which is also what keeps the node reachable at far zoom.
    const disc = discRadiusM > 0 ? (
      <Circle
        center={[site.rx_lat, site.rx_lon]}
        radius={discRadiusM}
        className="node-uncertainty-disc"
        pathOptions={{
          color: NODE,
          weight: 0,
          fillColor: NODE,
          fillOpacity: 0.16,
        }}
        interactive={false}
      />
    ) : null;
    const popup = (
      <Popup>
        {multi && <><strong>{site.nodes.length} nodes at this site</strong><br /></>}
        {discRadiusM > 0 && <>Location approximate: &plusmn;{site.location_uncertainty_km} km<br /></>}
        {site.nodes.map((n, i) => (
          <React.Fragment key={`site-node-${n.node_ref}`}>
            {i > 0 && <br />}
            <strong>{nodeLabel(n)}</strong><br />
            {/* Only an owner's own node carries the flag (useNodes), so this
                is its owner reading it.  Plain text in the popup's own ink, as
                the Show/Hide control is: a theme-coloured badge would be wrong
                on Leaflet's always-white popup in one of the two themes. */}
            {n.location_private && (
              <><span title={PRIVATE_DESCRIPTION}>Private: hidden from the public map</span><br /></>
            )}
            {/* A declared beam is quoted ONLY for a synthetic node, whose
                declared cone is what the simulator enforces before it emits a
                detection and so is its detection area by definition.  For a
                real node only measured coverage is quoted: its declared
                azimuth, width and range are configuration, most nodes' aim
                was never surveyed, and beside a calibration-point count they
                read as measurements.  The backend decides which is which and
                says so in empirical_polygon_source; see nodeSites.ts. */}
            {coverageLine(n)}
            {multi && (
              <>
                <br />
                {/* At a shared site the marker click can no longer stand for
                    "select this node" — there are two — so each block carries
                    its own control and the click just opens the popup. */}
                <button className="node-select" onClick={() => onSelectNode(n.node_ref)}>
                  {selectedNodeRef === n.node_ref ? "Hide" : "Show"}
                </button>
              </>
            )}
          </React.Fragment>
        ))}
      </Popup>
    );
    // A single-node site keeps the old behaviour: clicking the marker toggles
    // that node's overlay and opens the popup.
    const clickHandlers = multi ? undefined : { click: () => onSelectNode(site.nodes[0].node_ref) };
    if (site.isSynth) {
      // No per-node slices here: a CircleMarker is one canvas path with no
      // markup to cut, and the synthetic fleet is placed at distinct
      // coordinates so shared synthetic sites are not expected; the popup
      // still lists every node either way.
      return (
        <React.Fragment key={`site-${site.key}`}>
          {disc}
          <ScaledCircleMarker
            center={[site.rx_lat, site.rx_lon]}
            radius={5}
            // Purely a handle for the E2E suite, and top-level for the reason
            // the CoverageLayer note gives: a class in pathOptions is dropped.
            // A real site's divIcon carries `node-marker`, so the two kinds
            // are tellable apart in the DOM without reading the popup.
            className="node-marker-synthetic"
            pathOptions={{ color: NODE, fillColor: NODE, fillOpacity: 0.55, weight: 1.5 }}
            bubblingMouseEvents={false}
            eventHandlers={clickHandlers}
          >
            {popup}
          </ScaledCircleMarker>
        </React.Fragment>
      );
    }
    return (
      <React.Fragment key={`site-${site.key}`}>
        {disc}
        <Marker
          position={[site.rx_lat, site.rx_lon]}
          icon={nodeSiteIcon(site.nodes.length)}
          zIndexOffset={1000}
          eventHandlers={clickHandlers}
        >
          {popup}
        </Marker>
      </React.Fragment>
    );
  });
});

/* ── CoverageLayer: memoized — only re-renders when nodes or showCoverage changes ── */
const CoverageLayer = memo(function CoverageLayer({ visibleNodes, showCoverage }) {
  const { COVERAGE } = usePalette();
  if (!showCoverage) return null;
  return visibleNodes.map((n) => {
    // Measured coverage or nothing.  A node with no polygon used to get a
    // dashed theoretical Yagi sector drawn from its declared azimuth and
    // width — numbers nobody surveyed — which put a confident wedge on the map
    // for a node that had never been shown to detect anything.  "We have not
    // measured this yet" is drawn as empty space, which is what it is.
    if (!n.empirical_polygon || n.empirical_polygon.length < 3) return null;
    // Blurred edge as presentational honesty, not as the privacy mechanism:
    // a public node's coordinates are already fuzzed server-side, and its
    // polygon is approximate by construction anyway (a rigid translation of
    // the calibrated shape onto a fuzzed anchor).  A signed-in owner's own
    // nodes are the exception: they come from the owner API with the true
    // receiver and the true polygon, and only that owner is shown them
    // (nodeListing.ts).  A 1.5 px stroke under the blur reads as a glow, i.e.
    // as a boundary the data never established — so the outline goes and the
    // fill alone carries the region.
    return (
      <Polygon
        key={`coverage-${n.node_ref}`}
        positions={n.empirical_polygon}
        // className rides top-level, never inside pathOptions: the map wrapper
        // applies pathOptions with setStyle() after the layer exists, but
        // Leaflet only stamps options.className onto the element once, in
        // Renderer._initPath at construction.  A class in pathOptions is
        // therefore silently dropped and the blur below never applies —
        // verified live.  Top-level props do reach the constructor options.
        className="coverage-fuzzy"
        pathOptions={{
          color: COVERAGE,
          fillColor: COVERAGE,
          fillOpacity: 0.14,
          weight: 0,
        }}
        interactive={false}
      />
    );
  });
});

/* ── IlluminatorsLayer: TX (broadcast transmitter) positions the nodes use.
      Off by default — multiple nodes often share one illuminator, so we dedupe
      by TX coordinate and render one pink marker per unique transmitter with the
      list of nodes that bounce off it. Only the illuminators our own nodes use,
      not every broadcast tower in range (that would be unreadable clutter). ── */
const IlluminatorsLayer = memo(function IlluminatorsLayer({ visibleNodes, showIlluminators }) {
  const { ILLUMINATOR } = usePalette();
  if (!showIlluminators) return null;
  const byTx = new Map();
  for (const n of visibleNodes) {
    if (typeof n.tx_lat !== "number" || typeof n.tx_lon !== "number") continue;
    if (Math.abs(n.tx_lat) < 1e-6 && Math.abs(n.tx_lon) < 1e-6) continue;
    const key = `${n.tx_lat.toFixed(4)},${n.tx_lon.toFixed(4)}`;
    if (!byTx.has(key)) byTx.set(key, { lat: n.tx_lat, lon: n.tx_lon, nodes: [] });
    // Labels, not ids: this popup is as public as the node popups are.
    byTx.get(key).nodes.push(nodeLabel(n));
  }
  return [...byTx.entries()].map(([key, tx]) => (
    <ScaledCircleMarker
      key={`illum-${key}`}
      center={[tx.lat, tx.lon]}
      radius={6}
      pathOptions={{ color: ILLUMINATOR, fillColor: ILLUMINATOR, fillOpacity: 0.7, weight: 1.5 }}
      bubblingMouseEvents={false}
    >
      <Popup>
        <strong>Illuminator</strong><br />
        {tx.lat.toFixed(4)}, {tx.lon.toFixed(4)}<br />
        Used by {tx.nodes.length} node{tx.nodes.length === 1 ? "" : "s"}: {tx.nodes.join(", ")}
      </Popup>
    </ScaledCircleMarker>
  ));
});

/* ── FollowController: when "Follow" is on and an aircraft is selected, keep the
      map centred on its smoothed position. Reads smoothRef (60fps dead-reckoned)
      on a 100ms interval and pans without animation so it tracks smoothly.
      Toggle off (or deselect) to regain free pan/zoom. ── */
const FollowController = memo(function FollowController({ followSelected, selectedHex, smoothRef, onDisengage }) {
  const map = useMap();
  useEffect(() => {
    if (!followSelected || !selectedHex) return;
    const id = setInterval(() => {
      // Truth-only objects live under the namespaced key — without the
      // fallback, Follow silently did nothing for them.
      const sm = smoothRef.current?.[selectedHex]
        ?? smoothRef.current?.[groundTruthKey(selectedHex)];
      if (sm) {
        // A view centred on the aircraft, which the hash may carry, even after
        // a fit on the owner's nodes held the one before it (hashHold.ts).
        releaseView(map);
        map.panTo([sm.lat, sm.lon], { animate: false });
      }
    }, 100);
    // A manual drag means the user wants to look elsewhere — disengage follow.
    // panTo({animate:false}) above doesn't fire dragstart, so this only
    // triggers on genuine user panning (zoom stays followed, to look closer).
    const release = () => onDisengage?.();
    map.on("dragstart", release);
    return () => {
      clearInterval(id);
      map.off("dragstart", release);
    };
  }, [followSelected, selectedHex, map, smoothRef, onDisengage]);
  return null;
});

/* ── HashSync: pipes map move/zoom events into a parent callback so the
      enclosing component can mirror lat/lon/z into `location.hash` for
      deep-link sharing. Also draws three range rings (5/10/20 km) around
      the currently-selected aircraft when toggled on — done here because
      it needs `useMap()` to access the live smoothed position via
      `smoothRef`, which other map children already pattern. ── */
const HashSync = memo(function HashSync({ mode, onMove, showRangeRings, selectedHex, smoothRef }) {
  const { LANE_MN_ADSB } = usePalette();
  const map = useMapEvents({
    moveend: () => {
      // A view a fit framed on the owner's true node positions stays out of
      // the hash, and out of mapPosRef, which the toggles write it from
      // (hashHold.ts).
      if (viewHeldFromHash(map)) return;
      const c = map.getCenter();
      const view = { lat: c.lat, lon: c.lng, z: map.getZoom() };
      onMove?.(view);
      rememberView(mode, view);
    },
  });
  // Initial fire so the hash is correct even if the user never pans.
  useEffect(() => {
    const c = map.getCenter();
    onMove?.({ lat: c.lat, lon: c.lng, z: map.getZoom() });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  if (!showRangeRings || !selectedHex) return null;
  const sm = smoothRef.current?.[selectedHex]
    ?? smoothRef.current?.[groundTruthKey(selectedHex)];
  if (!sm) return null;
  // Three rings at 5/10/20 km — useful for judging "how far away" without
  // dropping into the detail panel.  Light, dashed strokes keep the rings
  // from competing with the aircraft icon.
  return (
    <>
      {[5000, 10000, 20000].map((r) => (
        <Circle
          key={r}
          center={[sm.lat, sm.lon]}
          radius={r}
          pathOptions={{ color: LANE_MN_ADSB, weight: 1, opacity: 0.5, fill: false, dashArray: "4 4" }}
        />
      ))}
    </>
  );
});

/* ── Main component ───────────────────────────────────────────── */

/** The animation loop rebuilds the React display array once per this many
 *  frames (2 Hz at 60 fps); positions move every frame, imperatively. */
const DISPLAY_EVERY_FRAMES = 30;
/** Points kept per hex in the frontend trail buffer: 30 s of the live 2 Hz
 *  sample, or the last 60 points of a replayed entry's own trail. */
const FRONTEND_TRAIL_MAX_POINTS = 60;

/**
 * Whether an entry's trail goes in the per-solve buffer (solveTrailsRef): a
 * DARK multinode solve that states where the solve was.  Restricted to this
 * one lane on purpose: single-node sources get WORSE under a centred window —
 * an arc-only track's position is the arc midpoint, which teleports along the
 * locus between detections, and the capture measured solver_single_node
 * deviation p90 8 m → 16 m at k=3 (the average smears across the jumps
 * instead of following them).  adsb_assisted solves are excluded because
 * their position is already anchored by a transponder fix, so there is
 * nothing to average down.
 */
function feedsSolveTrail(ac): boolean {
  return ac.position_source === "multinode_solve" && !ac.adsb_assisted
    && validLatLon(ac.solve_lat, ac.solve_lon);
}

/**
 * The archived trail, and the sigma on its last point, that a replay trail
 * buffer was built from, keyed by the buffer. Replay hands a track the same
 * trail array while its row is unchanged (synthesizeFrame), so a hex whose
 * buffer was built from the entry's own trail and sigma keeps it. Keyed by the
 * buffer rather than the hex, the record goes wherever the buffer goes: a
 * reset, forgetTrack and snapTrack drop both at once, and the next frame
 * rebuilds.
 */
const archivedTrailSources = new WeakMap<object, { trail: unknown; sigma: unknown }>();

/**
 * `feed` is the page's fleet. Unset, the hostname decides, which is what /map
 * does; the admin console's /sim passes "synthetic" (feedMode.ts). `ownerView`
 * off withholds the node-owner toggle whoever is signed in.
 */
export default function LiveAircraftMap({ feed, ownerView = true }: { feed?: FeedMode; ownerView?: boolean }) {
  const auth = useMapAuth(ownerView);
  // Resolved here rather than in each hook, so the feed, the node listing and
  // the layer defaults below cannot disagree about which fleet this page is.
  const mode = feed ?? defaultFeedMode();
  const [scope, setScope] = useState({ ownerOnly: false, initial: true });
  // Cleared, not just hidden, when the session ends on this page: the owner
  // feed authenticates with the cookie that went with it, and a later sign-in
  // should not bring the filter back unasked.
  if (scope.ownerOnly && !auth.user) setScope({ ownerOnly: false, initial: false });
  const ownerOnly = scope.ownerOnly && Boolean(auth.user);
  // The feed, animation stores, Leaflet layers and playback all belong to one
  // scope. Remount them together so a newly filtered feed cannot inherit old
  // positions or optional channels. Persisted display preferences survive.
  // The owner toggle alone keys it: a mounted map never changes fleet, because
  // /map and /sim are on different consoles.
  return (
    <AircraftMapScope
      key={String(ownerOnly)}
      mode={mode}
      ownerOnly={ownerOnly}
      restoreSelection={scope.initial}
      auth={auth}
      onOwnerChange={(ownerOnly) => setScope({ ownerOnly, initial: false })}
    />
  );
}

function AircraftMapScope({ mode, ownerOnly, restoreSelection, auth, onOwnerChange }) {
  const { ANOMALY, COVERAGE, LANE_MN_ADSB, LANE_MN_DARK, SELECTED, WARN } = usePalette();
  const theme = useResolvedTheme();
  /* ── Node-owner view ─────────────────────────────────────────── */
  // Resolved before the feed so `ownerOnly` can pick the server-filtered
  // /ws/aircraft/owner endpoint. Only takes effect once the user is logged in.
  const { user, ownedNodeRefs, loading: authLoading, syntheticFleet } = auth;
  const ownedSet = useMemo(() => new Set(ownedNodeRefs), [ownedNodeRefs]);

  /* ── Archive mode ───────────────────────────────────────────── */
  // A `t` in the hash replays the archive around that instant through the same
  // feed hook, in place of the socket: the replay's frames are ingested as
  // socket messages would be, so the icons, lanes, trails, discs and panel are
  // the live map's own. /sim has no archive (the explorer is a real-fleet
  // feature), so a `t` there is ignored. The archive has no owner view either:
  // its frames are the public real fleet whatever the owner toggle says.
  const archiveHash = useArchiveHash();
  const { setArchive } = archiveHash;
  // The map's visible bounds (ViewportTracker), here because the public
  // real-fleet feed is bound to them: the server sends only the aircraft
  // inside this box, cut down to its cap when the view is wider.
  const [viewport, setViewport] = useState(null);
  const feedBox = useMemo(() => feedBoxOf(viewport), [viewport]);
  const archive = isArchiveMode(mode, archiveHash.t);
  const replay = useArchiveReplay({
    active: archive,
    t: archiveHash.t,
    spanMin: archiveHash.span,
    rev: archiveHash.rev,
    bbox: feedBox,
  });
  // The archive answers only an account with API access. Once one of its
  // reads has refused this visitor the replay is closed (replay.refusal) and
  // the strip stops with it: every read would get the same answer.
  const availability = useTrackAvailability({
    active: archive && replay.refusal === null,
    clockMs: replay.clockMs,
    onRefused: replay.refuse,
  });
  // The map's clock. Null live, where everything reads the wall clock exactly
  // as it always has. In archive mode, the instant of the frame the stores
  // hold: every store is stamped with it, so everything that ages an entry
  // (the drift gate, the stale sweep, the teleport guard, list ages) reads it.
  // Render-phase readers take this value; the animation loop and the effects
  // read archiveClockRef, which an effect keeps in step below.
  const archiveClockMs = archiveClockOf(archive, replay.frameNowMs, replay.clockMs);

  /* ── Data feeds ─────────────────────────────────────────────── */
  const {
    aircraft,
    connected,
    trailsRef,
    groundTruthRef,
    groundTruthMetaRef,
    anomalyHexesRef,
    trailTick,
    groundTruthTick,
    historyRef,
    setPaused: setFeedPaused,
    arcsBufferRef,
    detectionsRef,
    resetEpoch,
    viewportClipped,
  } = useAircraftFeed(ownerOnly, mode, archive ? replay.source : null, feedBox);

  // The owner's own nodes, private ones included, come from the owner API in
  // place of their public entries; `user` is null where the owner view is off.
  const allNodes = useNodes(mode, user);
  // In owner mode the map shows only the user's own nodes. The aircraft/arc
  // feed is already server-filtered; this filters the node markers/coverage to
  // match. Falls back to all nodes when the toggle is off.
  const nodes = useMemo(
    () => (ownerOnly ? allNodes.filter((n) => ownedSet.has(n.node_ref)) : allNodes),
    [allNodes, ownerOnly, ownedSet],
  );
  // Per-node geometry lookup for the client-side bistatic-arc rebuilder.
  // Mirrors `nodes` content but keyed by node_ref for O(1) access inside the
  // DetectionArcs render tick.  Kept on a ref so the tick can read fresh
  // values without re-running the effect on every nodes-poll cycle (30 s).
  const nodesByRefRef = useRef({});
  useEffect(() => {
    const m = {};
    for (const n of nodes) m[n.node_ref] = n;
    nodesByRefRef.current = m;
  }, [nodes]);
  // Node ref → the node, for the handle the UI may print.  The ref is the
  // join key for everything the feed carries (ac.node_ref,
  // contributing_node_refs, the detecting-node lists), and the reactive twin
  // of nodesByRefRef above: the label has to re-render when the fleet changes,
  // the arc tick reads its copy imperatively.
  const nodesByRef = useMemo(() => {
    const m = {};
    for (const n of nodes) m[n.node_ref] = n;
    return m;
  }, [nodes]);
  const nodeLabelFor = useCallback((nodeRef) => nodeLabel(nodesByRef[nodeRef]), [nodesByRef]);

  /* ── Local UI state ─────────────────────────────────────────── */
  // URL-hash deep-link state — parsed once at mount.  Anything we find here
  // overrides the user's persisted preferences, so a teammate sharing a
  // link sees the exact view that was sent.
  const initialHash = useMemo(() => parseHash(), []);
  // Single-sourced from useUrlHashState — this was a character-for-character
  // inline copy of decodeLayers, maintained twice.
  const initialLayers = useMemo(
    () => (initialHash.layers ? decodeLayers(initialHash.layers) : null),
    [initialHash],
  );
  // The public map stays where it opens, and so does a sighting link, which
  // names the place as well as the time: the first data's fit must not move
  // the camera off either. Decided at mount, as FitBounds reads it.
  const [skipInitialFit] = useState(() => skipInitialFitFor(mode, ownerOnly, archive, initialHash));
  const [opening] = useState(() => openingView(mode, initialHash));

  const [displayAircraft, setDisplayAircraft] = useState([]);
  const [showCoverage, setShowCoverage] = useMapPreference("layer.coverage", initialLayers?.coverage ?? false);
  const [showTrails, setShowTrails] = useMapPreference("layer.trails", initialLayers?.trails ?? true);
  // Default GT on wherever the fleet is synthetic — there the truth overlay is
  // the reference you are comparing against. Off on a real-fleet page, where the
  // receivers are the thing being shown.
  //
  // Stored under its own key in the synthetic mode, because /map and /sim share
  // one origin's localStorage: without the suffix, turning ground truth on in
  // the simulator would turn it on over the real map too, where it is off by
  // design. The default mode keeps the original key so nobody loses the setting
  // they already have.
  const [groundTruthPref, setShowGroundTruth] = useMapPreference(
    mode === "synthetic" ? "layer.groundTruth.sim" : "layer.groundTruth",
    initialLayers?.groundTruth ?? mode !== "real",
  );
  // Live, truth comes only from a synthetic fleet, and the real-only feed
  // strips it server-side, so without both the layer has nothing to draw.
  // Derived rather than written back: the fleet flag can arrive after mount,
  // and the stored preference must survive the render before it does.
  // In archive mode the layer is the archived ADS-B traffic of the replayed
  // instant, which every page with an archive has (the replay's setAdsb).
  // The URL hash carries the preference too, so a shared link keeps it.
  const truthAvailable = archive || (Boolean(syntheticFleet) && mode !== "real");
  const showGroundTruth = truthAvailable && groundTruthPref;
  const [showLabels, setShowLabels] = useMapPreference("layer.labels", initialLayers?.labels ?? true);
  const [selectedHex, setSelectedHex] = useState(restoreSelection ? initialHash.hex ?? null : null);
  const [selectedNodeRef, setSelectedNodeRef] = useState(null);
  const [focusNonce, setFocusNonce] = useState(0);
  const [searchQuery, setSearchQuery] = useState("");
  const [paused, setPaused] = useState(false);
  // Read by the 60 fps loop (which has [] deps and can't see state) so pause
  // actually freezes the display instead of racing the playback slider.
  const pausedLoopRef = useRef(false);
  // Controlled slider position for the playback bar; null = live end.
  const [seekIndex, setSeekIndex] = useState(null);
  // The live pause belongs to the live feed. Entering or leaving the archive
  // drops it, so the replay starts unfrozen and the live feed comes back
  // running; in archive mode Space and the toolbar drive the replay instead.
  const [seenArchive, setSeenArchive] = useState(archive);
  if (archive !== seenArchive) {
    setSeenArchive(archive);
    setPaused(false);
    setSeekIndex(null);
  }
  const [sidebarCollapsed, setSidebarCollapsed] = useMapPreference("sidebar.collapsed", false);
  // On a phone the list is a sheet over the map rather than a rail beside
  // it, so it starts closed on every visit and leaves the rail's stored
  // choice alone.
  const phone = useMediaQuery(PHONE);
  const [listSheetOpen, setListSheetOpen] = useState(false);
  // On a touch screen a truth dot answers a tap from a finger's width away.
  useTouchTapTolerance(_gtCanvas);
  const [showAnomaliesOnly, setShowAnomaliesOnly] = useState(false);
  const [showIlluminators, setShowIlluminators] = useMapPreference("layer.illuminators", initialLayers?.illuminators ?? false);
  const [colorByAlt, setColorByAlt] = useMapPreference("layer.colorByAlt", initialLayers?.colorByAlt ?? false);
  const [followSelected, setFollowSelected] = useState(false);
  const [showFilters, setShowFilters] = useState(false);
  const [showStats, setShowStats] = useMapPreference("layer.stats", initialLayers?.stats ?? true);
  const [showRangeRings, setShowRangeRings] = useMapPreference("layer.rangeRings", initialLayers?.rangeRings ?? false);
  // Coverage-gap diagnostic defaults OFF: it draws one line per (aircraft,
  // node) pair, so a metro-scoped fleet whose nodes all cover the same airspace
  // turns the map into a thicket. Still available from the "Coverage gaps"
  // toolbar button and the `b` URL-hash layer.
  // Storage key is versioned (.v2) so the new default reaches anyone who
  // already has the old `tf.layer.inBeamDiag: true` persisted in localStorage —
  // without it, every existing user keeps seeing the lines.
  const [showInBeamDiag, setShowInBeamDiag] = useMapPreference("layer.inBeamDiag.v2", initialLayers?.inBeamDiag ?? false);
  // Detection arcs default ON — preserves the previously-unconditional render.
  const [showArcs, setShowArcs] = useMapPreference("layer.arcs", initialLayers?.arcs ?? true);
  // The replay's detection-arcs layer follows the map's arcs toggle.
  const { setArcs, setAdsb } = replay;
  useEffect(() => {
    setArcs(showArcs, nodesByRefRef);
  }, [setArcs, showArcs]);
  // The replay's ADS-B traffic follows the ground-truth layer: asked for only while G shows it.
  useEffect(() => {
    setAdsb(showGroundTruth);
  }, [setAdsb, showGroundTruth]);
  // 68% position-uncertainty disc around multi-node solves. Default ON: the
  // disc is the honest reading of a solved position, and hiding it by default
  // would leave the icon looking more precise than it is.
  const [showUncertainty, setShowUncertainty] = useMapPreference("layer.uncertainty", initialLayers?.uncertainty ?? true);
  const [showShortcutHelp, setShowShortcutHelp] = useState(false);
  // Enthusiast filters: altitude band (FL, hundreds of ft), speed floor, type.
  const [filters, setFilters] = useMapPreference("filters", { minFl: "", maxFl: "", minGs: "", type: "all" });
  // List sort & pinning. Pinned hex codes always render at the top of the
  // list and survive page reloads.
  const [sortMode, setSortMode] = useMapPreference("list.sort", "altitude");
  const [pinned, setPinned] = useMapPreference("list.pinned", []);
  const pinnedSet = useMemo(() => new Set(pinned || []), [pinned]);
  const togglePinned = useCallback((hex) => {
    if (!hex) return;
    setPinned((arr) => {
      const list = Array.isArray(arr) ? arr : [];
      return list.includes(hex) ? list.filter((h) => h !== hex) : [...list, hex];
    });
  }, [setPinned]);
  // Audio alert for emergency squawks (7500/7600/7700). One chime per
  // (hex, squawk) until the user clears the cache.
  const [soundOn, setSoundOn] = useMapPreference("sound.emergency", true);
  // User geolocation — opt-in. Drives the "you are here" marker and the
  // distance column in the list panel.
  const [userLoc, setUserLoc] = useState(null); // { lat, lon } | null
  // The basemap (positron, voyager or osm), and who chose it: a theme, or a
  // hand on the cycle control. Both are stored, because the basemap alone
  // cannot say: voyager is dark's default and also a stop on the cycle.
  const [tileTheme, setTileTheme] = useMapPreference("tile.theme", DEFAULT_BASEMAP[theme]);
  const [tileChosenBy, setTileChosenBy] = useMapPreference("tile.chosenBy", theme);

  // A basemap a theme chose follows the theme, including a change made while
  // the map was closed (the Header on another page, the OS overnight). One
  // chosen by hand stays: a theme switch is not a request to undo it.
  useEffect(() => {
    if (tileChosenBy === "hand" || tileChosenBy === theme) return;
    setTileTheme(DEFAULT_BASEMAP[theme]);
    setTileChosenBy(theme);
  }, [theme, tileChosenBy, setTileTheme, setTileChosenBy]);

  // Cycling onto the current theme's own default hands the basemap back to the
  // theme, so one stray click does not stop it following for good.
  const cycleBasemap = useCallback(() => {
    const next = tileTheme === "positron" ? "voyager" : tileTheme === "voyager" ? "osm" : "positron";
    setTileTheme(next);
    setTileChosenBy(next === DEFAULT_BASEMAP[theme] ? theme : "hand");
  }, [tileTheme, theme, setTileTheme, setTileChosenBy]);

  const animationFrameRef = useRef(null);
  const fixesRef = useRef({});   // hex → last server fix
  const smoothRef = useRef({});  // hex → { lat, lon, track } — smoothed render position
  const prevTsRef = useRef(null);
  const svgElemsRef = useRef({}); // hex → cached SVG DOM element (avoids querySelector every frame)
  const svgMissRef = useRef({});  // hex → retry-after ts for DOM lookup misses (negative cache)
  const rafFrameRef = useRef(0);  // throttle React re-renders to ~2fps (position/rotation at 60fps via direct L.Marker/DOM)
  const markerRegistryRef = useRef(new Map()); // hex → L.Marker for imperative 60fps setLatLng
  const latLngCacheRef    = useRef({});         // hex → L.LatLng — mutated in place to avoid per-frame allocation
  // Per-hex trail of smoothed lat/lon samples taken from the 60fps DR loop.
  // For arc-only tracks the backend's recent_positions stays at 1 point
  // (append_track_history dedupes positions < 5 m apart, and the arc midpoint
  // doesn't change between detections).  Sampling smoothRef into a frontend
  // buffer at ~2 Hz lets us draw a trail behind the dead-reckoned position
  // without needing backend changes.  Bounded to 60 samples per hex (30 s).
  const frontendTrailsRef = useRef({});  // hex → Array<[lat, lon, ts_sec]>
  const lastTrailSampleRef = useRef({}); // hex → last sample timestamp (ms)
  // Per-hex buffer of SOLVE-EPOCH positions for dark multinode tracks — the
  // feed's solve_lat/solve_lon, which only move when a new solve lands.  This
  // is a different substrate from frontendTrailsRef, not a different filter:
  // the 2 Hz buffer samples the icon, so it carries the backend's
  // dead-reckoning sawtooth (re-anchor step p90 116 m) and the 0.55 s glide
  // hook on top of the solver's scatter.  Averaging over solve epochs
  // (map/trails.ts smoothTrailPositions) removes both and cuts the remaining
  // scatter ~3x.  Bounded to 40 solves ≈ 40–120 s at the 1–3 s dark cadence.
  const solveTrailsRef = useRef({});  // hex → Array<[lat, lon, ts_sec, sigma_m?]>
  // One bundle over all eight per-object stores, so the prune paths are
  // three callers of trackStores.forgetTrack instead of three hand-kept
  // subsets (see map/trackStores.ts for the history).
  const allStoresRef = useRef(null);
  if (!allStoresRef.current) {
    allStoresRef.current = {
      get fixes() { return fixesRef.current; },
      get smooth() { return smoothRef.current; },
      get svgElems() { return svgElemsRef.current; },
      get svgMiss() { return svgMissRef.current; },
      get latLng() { return latLngCacheRef.current; },
      get trails() { return frontendTrailsRef.current; },
      get lastTrailSample() { return lastTrailSampleRef.current; },
      get solveTrails() { return solveTrailsRef.current; },
      get markerRegistry() { return markerRegistryRef.current; },
    };
  }

  /* ── Archive: the clock the loop and the effects read ───────── */
  // Declared before every effect that reads it, so a frame and its clock that
  // land in one commit are ingested on that clock. Null live.
  const archiveClockRef = useRef(null);
  useEffect(() => {
    archiveClockRef.current = archiveClockMs;
  }, [archiveClockMs]);
  // The archive never engages the live pause, which also froze the animation
  // loop: one carried in from the live map would leave the replay frozen.
  useEffect(() => {
    if (archive) pausedLoopRef.current = false;
  }, [archive]);

  /* ── Forget every per-hex store when the feed's stores reset ──
     The feed empties its own stores on a scope change (archive entered or
     left) and before a replayed frame that asks for it (a seek); resetEpoch
     counts those. These stores are the map's half of the same state, and they
     go with it, so nothing from another instant (a fix, a glide, a trail
     point, a cached LatLng) survives into the next one. Declared before the
     fix ingest below, so a seek's frame lands in empty stores within the same
     commit. `archive` is a dependency too, so the flip itself clears them
     before the loop can read old fixes on the new clock.
     The marker registry is left alone: it is kept by the mounted markers
     themselves, and one still mounted across the reset must keep being moved.
     A live map resets only at mount, onto stores that are already empty. */
  useEffect(() => {
    const hadFixes = Object.keys(fixesRef.current).length > 0;
    fixesRef.current = {};
    smoothRef.current = {};
    svgElemsRef.current = {};
    svgMissRef.current = {};
    latLngCacheRef.current = {};
    frontendTrailsRef.current = {};
    lastTrailSampleRef.current = {};
    solveTrailsRef.current = {};
    // Rebuild the display on the loop's next frame rather than at its usual
    // 2 Hz, so markers from before the reset are gone at once.
    if (hadFixes) rafFrameRef.current = DISPLAY_EVERY_FRAMES - 1;
  }, [resetEpoch, archive]);

  /* ── Record server fixes when new WS data arrives ───────────── */
  useEffect(() => {
    const archiveClock = archiveClockRef.current;
    const archiveMode = archiveClock != null;
    const now = mapNowMs(archiveClock);
    // Shared spherical helper — this held one of the map's five distance
    // implementations (equirect at 111.32); <1% apart, but one is enough.
    const distKm = distanceKm;
    for (const ac of aircraft) {
      if (!validLatLon(ac.lat, ac.lon)) continue;
      const prev = fixesRef.current[ac.hex];
      const posChanged = !prev || prev._fixLat !== ac.lat || prev._fixLon !== ac.lon;

      // Teleport guard: if a new fix arrives implausibly far from where the
      // icon is currently being rendered (smoothed/dead-reckoned), don't
      // glide across the gap (the exponential smoother would otherwise
      // animate a multi-km "supersonic swoosh" over ~2-3 s).  Instead snap
      // smoothRef directly to the new fix and drop the per-hex trail so the
      // polyline doesn't connect the old and new positions through the gap.
      // A jump is implausible when it exceeds (max aircraft ground speed)
      // × elapsed since the previous fix, plus a small tolerance.
      if (posChanged && prev) {
        const dtSec = Math.max((now - (prev._fixTs ?? now)) / 1000, 0.1);
        // 1.0 km/s ≈ Mach 3 — well above any civil/commercial target we
        // expect.  Anything beyond this is a solver/association glitch.
        const maxPlausibleKm = 0.6 + 1.0 * dtSec;
        const sm = smoothRef.current[ac.hex];
        const refLat = sm?.lat ?? prev._fixLat;
        const refLon = sm?.lon ?? prev._fixLon;
        const jumpKm = distKm(refLat, refLon, ac.lat, ac.lon);
        if (jumpKm > maxPlausibleKm) {
          snapTrack(ac.hex, allStoresRef.current, ac.lat, ac.lon, ac.track);
        }
      }

      fixesRef.current[ac.hex] = {
        ...ac,
        _key: ac.hex,
        _fixLat: ac.lat,
        _fixLon: ac.lon,
        // Last ground speed the feed actually stated for this track.  The
        // backend deletes `gs` from entries whose velocity it stopped trusting,
        // and the drift budget needs *some* speed for those (icons.drGsKt) —
        // an absent gs is not a stationary aircraft.  Deliberately NOT merged
        // back into `gs`: the 60 fps dead-reckoning projection must keep using
        // only what the feed stands behind.
        _lastGsKt: typeof ac.gs === "number" ? ac.gs : prev?._lastGsKt,
        // Only reset the position-anchor timestamp when the fix actually moved.
        // If the server re-broadcasts the same lat/lon (between solve cycles),
        // preserve _fixTs so dead-reckoning keeps projecting forward.
        _fixTs: posChanged ? now : (prev._fixTs ?? now),
        _updatedAt: now,
      };

      // Per-solve buffer for DARK multinode tracks (see solveTrailsRef and
      // feedsSolveTrail for why only that lane).
      const darkSolve = feedsSolveTrail(ac);
      // In replay every entry carries its track's archived trail, the solve
      // epochs up to the clock, and the hex's buffer IS that trail: the dark
      // lane's in the solve buffer, every other lane's in the frontend buffer
      // (which the loop no longer samples in replay). So one frame shows the
      // whole trail, at a paused link and on the first frame after a seek,
      // where adding a point per frame drew nothing until two had landed and
      // lost it all again at every reset. The trail ends at the current solve
      // and never runs past the clock, so nothing is pushed on top of it and
      // nothing the buffer held is kept. A buffer already built from this
      // very trail (the track's row has not moved) stands, rather than every
      // track's being rebuilt on every tick (see archivedTrailSources).
      const archivedTrail = archiveMode && ac.position_source === "multinode_solve"
        && Array.isArray(ac.recent_positions) ? ac.recent_positions : null;
      if (archivedTrail) {
        const store = darkSolve ? solveTrailsRef.current : frontendTrailsRef.current;
        const sigma = darkSolve ? ac.pos_sigma_m : undefined;
        const builtFrom = store[ac.hex] && archivedTrailSources.get(store[ac.hex]);
        if (!builtFrom || builtFrom.trail !== archivedTrail || builtFrom.sigma !== sigma) {
          const buf = darkSolve
            ? archiveTrailBuffer(archivedTrail, SOLVE_TRAIL_MAX_POINTS, sigma)
            : archiveTrailBuffer(archivedTrail, FRONTEND_TRAIL_MAX_POINTS);
          archivedTrailSources.set(buf, { trail: archivedTrail, sigma });
          store[ac.hex] = buf;
        }
      } else if (darkSolve) {
        let solves = solveTrailsRef.current[ac.hex];
        if (!solves) {
          // A hard turn makes the solver mint a new dark key for an aircraft
          // it already had one for, and retire the old one (solver.py's
          // _stale_coast_candidate).  The feed names the retired hex, and the
          // backend has already moved its own trail store across — but THIS
          // buffer is built client-side and keyed by hex, so without the
          // stitch the drawn dark trail would restart at the turn.  Seeding
          // it at first creation is the only moment the predecessor buffer is
          // guaranteed to still be here: the stale sweep drops it once the
          // retired hex stops appearing in the feed.
          const predHex = ac.predecessor_hex;
          const pred = predHex ? solveTrailsRef.current[predHex] : undefined;
          solves = stitchPredecessorTrail([], pred, SOLVE_TRAIL_STITCH_MAX_POINTS, SOLVE_TRAIL_MAX_POINTS);
          solveTrailsRef.current[ac.hex] = solves;
          // The predecessor's own buffer goes now rather than waiting out the
          // sweep: its key is retired server-side, so nothing will refresh it,
          // and the points it holds are now drawn under the new hex.
          if (pred && predHex) delete solveTrailsRef.current[predHex];
        }
        const lastSolve = solves[solves.length - 1];
        // solve_lat/solve_lon only change when a NEW solve lands; the feed
        // re-broadcasts the same pair at 1 Hz in between, and appending those
        // would weight one solve by however many flushes it survived.
        if (!lastSolve
            || Math.abs(lastSolve[0] - ac.solve_lat) > 1e-5
            || Math.abs(lastSolve[1] - ac.solve_lon) > 1e-5) {
          // A missing pos_sigma_m stays missing: the smoother only weights
          // by inverse variance when EVERY point in a window states one, so
          // an assumed value here would silently re-rank real sigmas.  The
          // fallback is applied inside smoothTrailPositions to the jump gate
          // alone (TRAIL_SOLVE_SIGMA_FALLBACK_M).
          const sigma = typeof ac.pos_sigma_m === "number" && ac.pos_sigma_m > 0 ? ac.pos_sigma_m : undefined;
          // Stamped with the solve's own epoch in replay, which the archive
          // row carries; live, with the time it arrived, as always.
          const tsS = solveTrailTsS(ac, now, archiveMode);
          solves.push(sigma === undefined
            ? [ac.solve_lat, ac.solve_lon, tsS]
            : [ac.solve_lat, ac.solve_lon, tsS, sigma]);
          if (solves.length > SOLVE_TRAIL_MAX_POINTS) solves.shift();
        }
      }
    }
    // One icon per physical aircraft across a lane transition: the ICAO-keyed
    // and mn<sha>-keyed entries for the same transponder are resolved down to
    // the fresher solve here, rather than waiting out the 8 s sweep below.
    reconcileAdsbPairs(aircraft, allStoresRef.current, now);
    // Drop stale entries no longer in the feed (skip truth-only — managed by their own effect)
    sweepStaleRadar(allStoresRef.current, now, STALE_AIRCRAFT_MS);
  }, [aircraft]);

  /* ── Continuous 60fps glide loop (dead-reckoning + exponential smoothing) ──
     In archive replay the same loop runs on the replay's clock and draws each
     icon exactly at its fix: no dead reckoning, no glide (displayPose). */
  useEffect(() => {
    // Smoothing time constant: lower = snappier, higher = more glide (seconds)
    const TAU = 0.55;

    const tick = (ts) => {
      // Paused: freeze everything.  The loop used to keep dead-reckoning and
      // pushing setDisplayAircraft at 2 Hz regardless, so a frame chosen on
      // the playback slider was clobbered by live data within ~500 ms —
      // playback was effectively non-functional.
      if (pausedLoopRef.current) {
        prevTsRef.current = ts;
        animationFrameRef.current = requestAnimationFrame(tick);
        return;
      }
      const dt = prevTsRef.current !== null ? Math.min((ts - prevTsRef.current) / 1000, 0.1) : 0;
      prevTsRef.current = ts;
      const alpha = dt > 0 ? 1 - Math.exp(-dt / TAU) : 1;

      const archiveClock = archiveClockRef.current;
      const archiveMode = archiveClock != null;
      const now = mapNowMs(archiveClock);
      // The DOM lookup's retry clock is the browser's, not the data's: on the
      // replay clock a paused replay would never retry a miss. Live it is the
      // same reading as `now`.
      const wallNow = archiveMode ? Date.now() : now;
      const fixes = fixesRef.current;
      for (const fix of Object.values(fixes)) {
        // Store key, not the display hex — ground-truth objects are namespaced
        // so a radar track sharing their ICAO hex can't overwrite them.
        const key = fix._key || fix.hex;
        // Live: dead-reckon the fix, then ease toward it (displayPose; arc-only
        // tracks get the much shorter ARC_DR_MAX_S window, since their backend
        // position is the arc midpoint and a 60 s glide walks them 7–11 km off
        // the measured locus). Archive: the fix itself.
        // The smooth entry is mutated in place — avoids 412 short-lived object
        // creations per frame — and displayPose reads `prev` before writing it.
        const prev = smoothRef.current[key];
        const sm = prev ?? (smoothRef.current[key] = { lat: 0, lon: 0, track: 0 });
        displayPose(fix, prev, now, alpha, archiveMode, sm);
        const sLat = sm.lat;
        const sLon = sm.lon;
        const sTrack = sm.track;

        // Update rotation directly on the DOM — avoids setIcon() every frame.
        // Ground-truth objects render on a canvas layer with no divIcon, and
        // their store key (gt:<hex>) never matches the ac-hex-<hex> class —
        // querying for them every frame was a permanent document-wide
        // selector miss, ~30k/s on testmap.  Arc-only tracks are skipped for
        // the same reason: they render no plane marker at all, so the lookup
        // could never succeed.  Misses for real markers are negative-cached
        // briefly: an aircraft outside the viewport or filtered out has no
        // DOM node until it re-enters.
        if (!fix._isTruth && fix.position_source !== POSITION_SOURCE_ARC_ONLY) {
          let svgEl = svgElemsRef.current[key];
          if (!svgEl || !svgEl.isConnected) {
            svgEl = null;
            delete svgElemsRef.current[key];
            const retryAt = svgMissRef.current[key] || 0;
            if (wallNow >= retryAt) {
              svgEl = document.querySelector(`.ac-hex-${CSS.escape(key)} svg`);
              if (svgEl) {
                svgElemsRef.current[key] = svgEl;
                delete svgMissRef.current[key];
              } else {
                svgMissRef.current[key] = wallNow + 2000;
              }
            }
          }
          if (svgEl) svgEl.style.transform = `rotate(${sTrack.toFixed(1)}deg)`;
        }

        // Imperative Leaflet position — reuse cached L.LatLng and call marker.update() directly
        // to avoid per-frame LatLng + event-object allocations (was ~25k allocs/s at 60fps×412).
        const marker = markerRegistryRef.current.get(key);
        if (marker) {
          let ll = latLngCacheRef.current[key];
          if (ll) { ll.lat = sLat; ll.lng = sLon; }
          else { ll = L.latLng(sLat, sLon); latLngCacheRef.current[key] = ll; }
          // Always bind our cached LatLng to the marker — when React re-renders
          // an AircraftMarker (altitude band change, selection, etc.), the new
          // L.Marker has a fresh _latlng that isn't our cached object.
          if (marker._latlng !== ll) marker._latlng = ll;
          marker.update();
        }

        // Sample the smoothed position into a per-hex trail buffer at ~2 Hz
        // (every 500 ms).  This is the source for the trail polyline on
        // arc-only tracks whose backend recent_positions stays at 1 point
        // because the arc midpoint doesn't move between detections.
        // Off in replay, where the icon does not glide: the fix ingest fills
        // this buffer from each replayed entry's own trail instead.
        if (!archiveMode) {
          const lastSample = lastTrailSampleRef.current[key] || 0;
          if (now - lastSample >= 500) {
            lastTrailSampleRef.current[key] = now;
            let trail = frontendTrailsRef.current[key];
            if (!trail) { trail = []; frontendTrailsRef.current[key] = trail; }
            trail.push([sLat, sLon, now / 1000]);
            if (trail.length > FRONTEND_TRAIL_MAX_POINTS) trail.shift();
          }
        }
      }

      // Build React display array at 2fps only — avoids ~25k spread-object allocations/s at 60fps.
      rafFrameRef.current = (rafFrameRef.current + 1) % DISPLAY_EVERY_FRAMES;
      if (rafFrameRef.current === 0) {
        // Truth objects age out here (render-loop driven) because their
        // arrival-driven prune never fires once the feed stops — stale blue
        // dots dead-reckoned forever.
        sweepStaleGroundTruthFixes(allStoresRef.current, now, GT_FEED_STALE_MS);
        const arr = [];
        for (const fix of Object.values(fixes)) {
          const sm = smoothRef.current[fix._key || fix.hex];
          if (!sm) continue;
          arr.push({ ...fix, lat: sm.lat, lon: sm.lon, track: sm.track });
        }
        setDisplayAircraft(arr);
      }
      animationFrameRef.current = requestAnimationFrame(tick);
    };

    animationFrameRef.current = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(animationFrameRef.current);
  }, []);  

  /* ── Derived: radar-detected only (exclude pure ADS-B not seen by radar) ── */
  const radarAircraft = useMemo(
    () => {
      let base = displayAircraft.filter((ac) => ac.position_source || ac.multinode);
      if (showAnomaliesOnly) base = base.filter((ac) => ac.is_anomalous);
      // Enthusiast filters: altitude (flight level = alt_baro/100), ground speed, type.
      const minFl = filters.minFl === "" ? null : Number(filters.minFl);
      const maxFl = filters.maxFl === "" ? null : Number(filters.maxFl);
      const minGs = filters.minGs === "" ? null : Number(filters.minGs);
      base = base.filter((ac) => {
        const fl = (ac.alt_baro ?? 0) / 100;
        if (minFl != null && fl < minFl) return false;
        if (maxFl != null && fl > maxFl) return false;
        if (minGs != null && (ac.gs ?? 0) < minGs) return false;
        if (filters.type === "drone" && ac.target_class !== "drone") return false;
        if (filters.type === "aircraft" && ac.target_class === "drone") return false;
        if (filters.type === "multinode" && !(ac.multinode || ac.position_source === "multinode_solve")) return false;
        return true;
      });
      return base;
    },
    [displayAircraft, showAnomaliesOnly, filters],
  );

  const anomalyCount = useMemo(
    () => displayAircraft.filter((ac) => (ac.position_source || ac.multinode) && ac.is_anomalous).length,
    [displayAircraft],
  );

  /* ── Derived: truth-only aircraft ───────────────────────────── */
  /* ── Feed ground-truth objects into fixesRef so the 60fps loop dead-reckons them ── */
  useEffect(() => {
    // Stamped and pruned on the map's clock: the replayed frame's in archive mode.
    const archiveClock = archiveClockRef.current;
    const now = mapNowMs(archiveClock);
    const activeGtKeys = applyGroundTruthFixes(
      fixesRef.current, groundTruthRef.current, groundTruthMetaRef.current, now,
    );
    pruneGroundTruthFixes(allStoresRef.current, activeGtKeys, now, groundTruthPruneGraceMs(archiveClock != null));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [groundTruthTick]);

  // trailTick still drives trail rendering; groundTruthTick drives this expensive
  // recompute only when the ground-truth dataset is actually replaced (~1Hz).
  // Positions are now read from displayAircraft (60fps smoothed) rather than
  // raw groundTruthRef so ground-truth dots move continuously like radar tracks.
  const truthOnlyAircraft = useMemo(
    () => displayAircraft.filter((ac) => ac._isTruth),
    [displayAircraft],
  );
  // The legend keys only the truth classes on the map.
  const truthClassesPresent = useMemo(
    () => new Set(truthOnlyAircraft.map((ac) => truthClass(ac))),
    [truthOnlyAircraft],
  );


  /* ── Derived: viewport culling ──────────────────────────────── */
  const filteredAircraft = useMemo(() => {
    if (!searchQuery.trim()) return radarAircraft;
    const q = searchQuery.trim().toLowerCase();
    return radarAircraft.filter(
      (ac) => (ac.hex || "").toLowerCase().includes(q) || (ac.flight || "").toLowerCase().includes(q),
    );
  }, [radarAircraft, searchQuery]);

  // Zoomed out, less the aircraft whose icons would pile onto another's. The
  // selected and the flagged keep theirs, then those already drawn, so icons do
  // not trade places as they fly past each other. An aircraft with no icon
  // (hidden for the reasons given where the markers are drawn) is left as it is.
  const drawnHexesRef = useRef(new Set());
  const visibleAircraft = useMemo(() => {
    const inView = filteredAircraft.filter((ac) => ac.hex === selectedHex || isAircraftInViewport(ac, viewport));
    const now = mapNowMs(archiveClockMs);
    return declutter(inView, viewport?.zoom, (ac) => {
      const isSelected = ac.hex === selectedHex;
      if (!hasIcon(ac) || drIconState(ac, now, isSelected) === "hidden") return null;
      if (isSelected) return 0;
      if (anomalyHexesRef.current.has(ac.ground_truth_hex || ac.hex)) return 1;
      return drawnHexesRef.current.has(ac.hex) ? 2 : 3;
    });
  }, [filteredAircraft, selectedHex, viewport, archiveClockMs, anomalyHexesRef]);
  // Clock for the drift gate (hideDrIcon), read ONCE per render rather than
  // per aircraft — this component re-renders at the 2 Hz displayAircraft
  // cadence, which is also the hide/revive latency. The wall clock live, the
  // replay's frame clock in archive mode.
  const markerNow = mapNowMs(archiveClockMs);
  // Ref mirrors for the imperative layers: their effects read data inside
  // their own tick instead of keying on these 2 Hz array identities, which
  // used to tear every Leaflet object down twice a second.
  const visibleAircraftRef = useRef(visibleAircraft);
  const radarAircraftRef = useRef(radarAircraft);
  const selectedHexRef = useRef(selectedHex);
  useEffect(() => {
    visibleAircraftRef.current = visibleAircraft;
    drawnHexesRef.current = new Set(visibleAircraft.map((ac) => ac.hex));
  }, [visibleAircraft]);
  useEffect(() => { radarAircraftRef.current = radarAircraft; }, [radarAircraft]);
  useEffect(() => { selectedHexRef.current = selectedHex; }, [selectedHex]);

  // No viewport filter — the L.canvas renderer handles off-screen dots natively.
  // Removing the filter means:
  //  1. All truth aircraft appear IMMEDIATELY on toggle (no blank-until-pan).
  //  2. Every pan no longer re-triggers this memo + GroundTruthCanvasLayer.useEffect.
  const visibleTruthOnlyAircraft = useMemo(
    () => showGroundTruth ? truthOnlyAircraft : [],
    [showGroundTruth, truthOnlyAircraft],
  );

  const visibleNodes = useMemo(
    () => nodes.filter((node) => isPointInViewport(node.rx_lat, node.rx_lon, viewport, 0.3)),
    [nodes, viewport],
  );

  /* ── Derived: trail for selected aircraft ───────────────────── */
  // The feed replaces trail arrays on update. Depend on the selected array
  // itself, rather than scanning every trail or depending on its stable ref.
  const selectedFeedTrail = selectedHex ? trailsRef.current[selectedHex] : null;
  const visibleTrailEntries = useMemo(() => {
    if (!Array.isArray(selectedFeedTrail)) return [];
    return selectedFeedTrail.some((p) => isPointInViewport(p[0], p[1], viewport))
      ? [[selectedHex, selectedFeedTrail]]
      : [];
  }, [selectedHex, selectedFeedTrail, viewport]);

  // In replay, the frame's own entry for the selection: null live, and when the
  // frame has no such track (see selectedTrail).
  const archiveSelectedEntry = useMemo(
    () => (archive && selectedHex ? aircraft.find((ac) => ac.hex === selectedHex) ?? null : null),
    [archive, selectedHex, aircraft],
  );

  // { body, head }: `body` is the solid gradient trail, `head` the dashed
  // continuation to the live icon.  `head` is only ever non-empty for a dark
  // multinode selection, where it carries the newest floor(k/2) solves that
  // the centred average cannot reach yet (see AircraftTrailsLayer).
  const selectedTrail = useMemo(() => {
    if (!selectedHex) return { body: [], head: [] };
    let tip;
    let solveBuf;
    let frontTrail;
    if (archive) {
      // Replay draws the selection from the frame this render holds: its
      // entry's own trail, mapped as the fix ingest maps it into the buffers,
      // and its position, where replay draws the icon. The buffers and the
      // icon's pose are filled after the render (the fix ingest, the loop), so
      // here they still hold the frame before, and after a reset (a link, a
      // long or a backward seek) that is nothing, or another instant. A track
      // the frame does not hold has no trail. The frontend buffer adds
      // nothing to the feed's trail below: in replay it holds the same
      // points, never newer.
      const ac = archiveSelectedEntry;
      if (!ac) return { body: [], head: [] };
      tip = validLatLon(ac.lat, ac.lon) ? [ac.lat, ac.lon] : null;
      solveBuf = feedsSolveTrail(ac) && Array.isArray(ac.recent_positions)
        ? archiveTrailBuffer(ac.recent_positions, SOLVE_TRAIL_MAX_POINTS, ac.pos_sigma_m)
        : null;
      frontTrail = null;
    } else {
      // smoothRef is updated at 60fps (vs displayedAircraftRef which is only 2fps)
      // so the trail tip connects exactly to the current smoothed position.
      // A truth-only selection has no radar entry under its bare hex; fall back
      // to the namespaced ground-truth key so its trail tip still tracks.
      const animated = smoothRef.current[selectedHex] ?? smoothRef.current[groundTruthKey(selectedHex)];
      tip = animated?.lat && animated?.lon ? [animated.lat, animated.lon] : null;
      solveBuf = solveTrailsRef.current[selectedHex];
      frontTrail =
        frontendTrailsRef.current[selectedHex] ?? frontendTrailsRef.current[groundTruthKey(selectedHex)];
    }

    // Dark multinode: draw the SOLVE path, averaged, exactly as the unselected
    // trails do — and nothing else.  The backend's recent_positions are the
    // dead-reckoned 1 Hz flushes (re-anchor step p90 116 m) and the frontend
    // buffer is the icon's glide path, so splicing either one in would put the
    // two error sources this substrate exists to remove back into the line.
    if (solveBuf && solveBuf.length >= 2) {
      const { smoothed, head } = smoothTrailPositions(solveBuf, { k: TRAIL_SMOOTH_K, sigmaFallbackM: TRAIL_SOLVE_SIGMA_FALLBACK_M });
      const tail = [
        ...(smoothed.length ? [smoothed[smoothed.length - 1]] : []),
        ...head,
        ...(tip ? [tip] : []),
      ];
      return { body: smoothed, head: tail.length >= 2 ? tail : [] };
    }

    // Start from backend's recent_positions if present.
    const pts = [];
    let lastBackTs = -Infinity;
    if (visibleTrailEntries.length) {
      const [, positions] = visibleTrailEntries[0];
      const sampled = sampleTrailPositions(positions);
      for (const p of sampled) pts.push([p[0], p[1]]);
      // recent_positions tuples are [lat, lon, alt, ts_sec] (types.TrailPoint,
      // and mergeTrailPositions orders on that index), so the backend tail's
      // own timestamp is available and nothing has to be inferred.
      lastBackTs = sampled.length ? (sampled[sampled.length - 1]?.[3] ?? -Infinity) : -Infinity;
    }
    // Merge in the frontend trail (per-hex smoothed samples at 2 Hz).
    // For arc-only tracks the backend recent_positions stays at 1 point
    // because the arc midpoint doesn't move between detections, so without
    // this fallback the selected aircraft would render no trail at all.
    //
    // Only samples NEWER than the backend tail are appended.  The two buffers
    // overlap: recent_positions runs up to the last flush while the frontend
    // buffer holds a full 30 s, so concatenating the whole of it made the
    // polyline run to now, jump back 30 s, and re-traverse the same ground —
    // the "doubled head".  The old dedup only dropped a frontend sample
    // COINCIDENT with the backend tail, which a dead-reckoned tail almost
    // never is, so it fired essentially never.
    if (frontTrail && frontTrail.length) {
      for (const [lat, lon, ts] of frontTrail) {
        if (ts <= lastBackTs) continue;
        const last = pts[pts.length - 1];
        if (last && Math.abs(last[0] - lat) < 1e-5 && Math.abs(last[1] - lon) < 1e-5) continue;
        pts.push([lat, lon]);
      }
    }
    if (tip) {
      const last = pts[pts.length - 1];
      if (!last || Math.abs(last[0] - tip[0]) > 0.00001 || Math.abs(last[1] - tip[1]) > 0.00001) {
        pts.push(tip);
      }
    }
    return { body: pts, head: [] };
  }, [selectedHex, visibleTrailEntries, archive, archiveSelectedEntry]);

  const selectedAc = selectedHex
    ? radarAircraft.find((ac) => ac.hex === selectedHex) || truthOnlyAircraft.find((ac) => ac.hex === selectedHex)
    : null;

  // Nodes with a live detection of the selected simulated object — read from
  // the detection-presence oracle (per-aircraft signals ∪ the detecting_nodes
  // feed key).  trailTick advances on every ingest, so this refreshes at the
  // feed cadence without its own timer. Aged on the map's clock, the one the
  // detections were stamped with.
  const selectedTruthDetectingNodes = useMemo(() => {
    if (!selectedAc?._isTruth) return [];
    return detectingNodeRefsFor(
      detectionsRef.current, selectedAc.hex, markerNow, ARC_TOTAL_LIFE_MS,
    );
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedAc, trailTick]);

  /* ── Side-effects ───────────────────────────────────────────── */
  useEffect(() => {
    if (!showGroundTruth && selectedHex && truthOnlyAircraft.some((ac) => ac.hex === selectedHex)) {
      setSelectedHex(null);
    }
  }, [showGroundTruth, selectedHex, truthOnlyAircraft]);

  /* ── Callbacks ──────────────────────────────────────────────── */
  const handleViewportChange = useCallback((next) => {
    setViewport((prev) => {
      if (prev && Math.abs(prev.north - next.north) < 0.01 && Math.abs(prev.south - next.south) < 0.01 && Math.abs(prev.east - next.east) < 0.01 && Math.abs(prev.west - next.west) < 0.01) return prev;
      return next;
    });
  }, []);

  const handleTogglePause = useCallback(() => {
    const next = !paused;
    setPaused(next);
    setFeedPaused(next);
    pausedLoopRef.current = next;
    setSeekIndex(next ? historyRef.current.length - 1 : null);
  }, [paused, setFeedPaused, historyRef]);

  function handleHistorySeek(index) {
    if (index >= 0 && index < historyRef.current.length) {
      setSeekIndex(index);
      setDisplayAircraft(historyRef.current[index].aircraft);
    }
  }

  // Archive entry and exit both go through the hash, which is the archive
  // mode's single source: entry sets `t`, and leaving drops it, which drops
  // the replay's source so the feed reopens its socket.
  const openArchive = useCallback(() => setArchive(archiveEntryMs(Date.now())), [setArchive]);
  const jumpToNow = useCallback(() => setArchive(null), [setArchive]);
  const { togglePlay: toggleReplay } = replay;

  // Selecting never moves the camera, from any entry point — icon, ground-truth
  // dot, arc, list row.  A click on an aircraft asks to inspect it, not to
  // relocate the viewport the user set; the map moves only on the initial fit,
  // the Toolbar "Fit" button, the owner-mode switch and opt-in Follow.
  const handleSelectAircraft = useCallback((hex) => {
    setSelectedHex((prev) => (prev === hex ? null : hex));
  }, []);

  const handleSelectNode = useCallback((nodeRef) => {
    setSelectedNodeRef((prev) => (prev === nodeRef ? null : nodeRef));
  }, []);

  const handleMapClick = useCallback(() => {
    setSelectedNodeRef(null);
    setSelectedHex(null);
  }, []);

  /* ── URL-hash mirror ─────────────────────────────────────────
     One throttled writer fed by both map move/zoom events and
     toggle/selection changes. Lets users share a deep-link URL that
     re-creates the same view + selected aircraft on load. */
  const writeHash = useHashWriter();
  const mapPosRef = useRef({ lat: initialHash.lat, lon: initialHash.lon, z: initialHash.z });
  const handleMapMove = useCallback((p) => {
    mapPosRef.current = p;
    writeHash({
      lat: p.lat, lon: p.lon, z: p.z,
      hex: selectedHex,
      layers: encodeLayers({
        coverage: showCoverage, labels: showLabels, trails: showTrails,
        groundTruth: groundTruthPref, illuminators: showIlluminators,
        colorByAlt, stats: showStats, rangeRings: showRangeRings,
        inBeamDiag: showInBeamDiag, arcs: showArcs, uncertainty: showUncertainty,
      }),
    });
  }, [writeHash, selectedHex, showCoverage, showLabels, showTrails, groundTruthPref, showIlluminators, colorByAlt, showStats, showRangeRings, showInBeamDiag, showArcs, showUncertainty]);

  // Push hash when selection or toggles change without waiting for a pan.
  useEffect(() => {
    const p = mapPosRef.current;
    writeHash({
      lat: p.lat, lon: p.lon, z: p.z,
      hex: selectedHex,
      layers: encodeLayers({
        coverage: showCoverage, labels: showLabels, trails: showTrails,
        groundTruth: groundTruthPref, illuminators: showIlluminators,
        colorByAlt, stats: showStats, rangeRings: showRangeRings,
        inBeamDiag: showInBeamDiag, arcs: showArcs, uncertainty: showUncertainty,
      }),
    });
  }, [writeHash, selectedHex, showCoverage, showLabels, showTrails, groundTruthPref, showIlluminators, colorByAlt, showStats, showRangeRings, showInBeamDiag, showArcs, showUncertainty]);

  /* ── Keyboard shortcuts ─────────────────────────────────────
     Single-letter bindings.  Suppressed while typing in inputs so the
     search box still works.  See ShortcutHelp for the user-facing list. */
  const searchInputRef = useRef(null);
  const exportSelectedTrail = useCallback(() => {
    if (!selectedHex) { toast("Select an aircraft first", { tone: "warn" }); return; }
    const ac = (radarAircraft || []).find((a) => a.hex === selectedHex);
    if (!ac) {
      // Truth-only selection: no radar track, but the ground-truth trail is
      // still exportable.  This used to return silently — a dead keystroke.
      const gtRows = groundTruthRef.current?.[selectedHex] || [];
      if (!gtRows.length) { toast("No trail data for this object", { tone: "warn" }); return; }
      const gtCsv = trailToCsv(selectedHex, "", gtRows);
      downloadCsv(`trail-${selectedHex}-${Date.now()}.csv`, gtCsv);
      toast(`Exported ${gtRows.length} ground-truth points`, { tone: "success" });
      return;
    }
    // Prefer the backend-fed trail (alt + ms timestamps); fall back to the
    // frontend smoothed trail (no altitude) when no backend points exist.
    const rows =
      (trailsRef.current && trailsRef.current[ac.hex]) ||
      (frontendTrailsRef.current && frontendTrailsRef.current[ac.hex]) ||
      [];
    if (!rows.length) { toast("No trail data yet", { tone: "warn" }); return; }
    const csv = trailToCsv(ac.hex, ac.flight, rows);
    downloadCsv(`trail-${ac.hex}-${Date.now()}.csv`, csv);
    toast(`Exported ${rows.length} points`, { tone: "success" });
  }, [selectedHex, radarAircraft, trailsRef, groundTruthRef]);

  const exportAllTrails = useCallback(() => {
    const csv = trailsToBulkCsv(radarAircraft || [], trailsRef.current || {});
    downloadCsv(`retina-trails-${Date.now()}.csv`, csv);
    toast(`Exported ${radarAircraft?.length || 0} aircraft`, { tone: "success" });
  }, [radarAircraft, trailsRef]);

  const shareLink = useCallback(() => {
    // The hash already encodes view + layers + selection — `location.href`
    // is the canonical share URL.
    copyToClipboard(window.location.href, "Link copied to clipboard");
  }, []);

  const locateMe = useCallback(() => {
    if (!navigator.geolocation) { toast("Geolocation unavailable", { tone: "error" }); return; }
    toast("Locating…", { tone: "info" });
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        setUserLoc({ lat: pos.coords.latitude, lon: pos.coords.longitude });
        setFollowSelected(false);
        toast("Location set", { tone: "success" });
      },
      (err) => {
        toast(`Location: ${err.message || "denied"}`, { tone: "error" });
      },
      { enableHighAccuracy: false, maximumAge: 60_000, timeout: 8_000 },
    );
  }, []);

  // Emergency squawk audio + visual nudge. Runs once per render-tick;
  // dedupes internally so the same aircraft only chimes once.
  useEffect(() => {
    const fired = checkEmergencySquawks(radarAircraft || [], soundOn);
    for (const ev of fired) {
      toast(`⚠ Squawk ${ev.squawk} — ${ev.hex.toUpperCase()}`, { tone: "error", durationMs: 6000 });
    }
  }, [radarAircraft, soundOn]);
  // Forget alerted-cache when the operator pauses/resumes so a long-running
  // emergency re-announces after a deliberate reset.
  useEffect(() => { if (!paused) resetEmergencyAlertCache(); }, [paused]);

  const shortcutMap = useMemo(() => ({
    "?": () => setShowShortcutHelp((v) => !v),
    "/": (e) => { e.preventDefault?.(); searchInputRef.current?.focus?.(); },
    "Escape": () => {
      if (showShortcutHelp) { setShowShortcutHelp(false); return; }
      if (searchQuery) { setSearchQuery(""); return; }
      setSelectedHex(null);
    },
    // The replay's play/pause in archive mode, where the live pause never engages.
    " ": () => (archive ? toggleReplay() : handleTogglePause()),
    f: () => setShowFilters((v) => !v),
    l: () => setShowLabels((v) => !v),
    t: () => setShowTrails((v) => !v),
    c: () => setShowCoverage((v) => !v),
    i: () => setShowIlluminators((v) => !v),
    g: () => { if (truthAvailable) setShowGroundTruth((v) => !v); },
    a: () => setColorByAlt((v) => !v),
    s: () => setShowStats((v) => !v),
    r: () => setShowRangeRings((v) => !v),
    d: () => setShowArcs((v) => !v),
    x: () => exportSelectedTrail(),
    X: () => exportAllTrails(),
    p: () => { if (selectedHex) { togglePinned(selectedHex); toast(pinnedSet.has(selectedHex) ? "Unpinned" : "Pinned"); } },
    m: () => locateMe(),
    n: () => { setSoundOn((v) => { toast(v ? "Sound off" : "Sound on"); return !v; }); },
  }), [truthAvailable, showShortcutHelp, searchQuery, archive, toggleReplay, handleTogglePause, exportSelectedTrail, exportAllTrails, locateMe, selectedHex, togglePinned, pinnedSet, setSoundOn, setShowLabels, setShowTrails, setShowCoverage, setShowIlluminators, setShowGroundTruth, setColorByAlt, setShowStats, setShowRangeRings, setShowArcs]);
  useKeyboardShortcuts(shortcutMap);

  function computeError(hex, ac) {
    const gtHex = ac.ground_truth_hex || hex;
    // Compare against the SMOOTHED ground-truth position — the same one the
    // yellow error line on the map is drawn from — so the panel number and
    // the drawn line agree.  Comparing dead-reckoned radar against the raw
    // last GT point added up to ~0.25 km of pure timing skew at 480 kt, and
    // used a third flat-earth constant (111.0) 0.3% off the shared helper.
    const sm = smoothRef.current?.[groundTruthKey(gtHex)];
    let gtLat, gtLon;
    if (sm) {
      gtLat = sm.lat;
      gtLon = sm.lon;
    } else {
      const gtTrail = groundTruthRef.current[gtHex];
      if (!gtTrail || !gtTrail.length) return null;
      const last = gtTrail[gtTrail.length - 1];
      gtLat = last[0];
      gtLon = last[1];
    }
    // Arc-only tracks: shortest distance from GT to the measured locus (the
    // same rule MatchedGroundTruthLayer draws) — the midpoint is a display
    // convention, not a position estimate.
    if (ac.position_source === POSITION_SOURCE_ARC_ONLY) {
      const near = arcNearestPoint(
        ac, nodesByRefRef.current?.[ac.node_ref], gtLat, gtLon,
      );
      if (near) return near.distKm;
    }
    return distanceKm(ac.lat, ac.lon, gtLat, gtLon);
  }

  function formatSecondsAgo(ts) {
    const sec = Math.round((Date.now() - ts) / 1000);
    return sec <= 0 ? "now" : `-${sec}s`;
  }

  /* ── Render ─────────────────────────────────────────────────── */
  return (
    <div className={"live-map-container" + (showLabels ? "" : " tf-hide-error-labels")}>
      <Toolbar
        connected={connected}
        // In archive mode the pill reads ARCHIVE and the pause button is the
        // replay's play/pause, so `paused` is the replay's.
        archive={archive}
        paused={archive ? !replay.playing : paused}
        atLiveEdge={replay.atLiveEdge}
        onOpenArchive={archiveAvailable(mode) && !archive ? openArchive : undefined}
        aircraftCount={radarAircraft.length + (showGroundTruth ? truthOnlyAircraft.length : 0)}
        anomalyCount={anomalyCount}
        showCoverage={showCoverage}
        showLabels={showLabels}
        showTrails={showTrails}
        showGroundTruth={showGroundTruth}
        truthAvailable={truthAvailable}
        showAnomaliesOnly={showAnomaliesOnly}
        showIlluminators={showIlluminators}
        colorByAlt={colorByAlt}
        followSelected={followSelected}
        showFilters={showFilters}
        showStats={showStats}
        showRangeRings={showRangeRings}
        showInBeamDiag={showInBeamDiag}
        showArcs={showArcs}
        showUncertainty={showUncertainty}
        soundOn={soundOn}
        tileTheme={tileTheme}
        hasUserLoc={!!userLoc}
        onToggleCoverage={() => setShowCoverage((v) => !v)}
        onToggleLabels={() => setShowLabels((v) => !v)}
        onToggleTrails={() => setShowTrails((v) => !v)}
        onToggleGroundTruth={() => setShowGroundTruth((v) => !v)}
        onToggleAnomaliesOnly={() => setShowAnomaliesOnly((v) => !v)}
        onToggleIlluminators={() => setShowIlluminators((v) => !v)}
        onToggleColorByAlt={() => setColorByAlt((v) => !v)}
        onToggleFollow={() => setFollowSelected((v) => !v)}
        onToggleFilters={() => setShowFilters((v) => !v)}
        onToggleStats={() => setShowStats((v) => !v)}
        onToggleRangeRings={() => setShowRangeRings((v) => !v)}
        onToggleInBeamDiag={() => setShowInBeamDiag((v) => !v)}
        onToggleArcs={() => setShowArcs((v) => !v)}
        onToggleUncertainty={() => setShowUncertainty((v) => !v)}
        onToggleSound={() => setSoundOn((v) => !v)}
        onCycleTheme={cycleBasemap}
        onShare={shareLink}
        onLocate={locateMe}
        onExportAll={exportAllTrails}
        onShowHelp={() => setShowShortcutHelp(true)}
        onTogglePause={archive ? toggleReplay : handleTogglePause}
        onFit={() => setFocusNonce((n) => n + 1)}
        filters={filters}
        onFiltersChange={setFilters}
      />

      <div className="live-map-body">
        <AircraftListPanel
          allAircraft={radarAircraft}
          truthOnly={showGroundTruth ? truthOnlyAircraft : []}
          selectedHex={selectedHex}
          onSelect={handleSelectAircraft}
          collapsed={phone ? !listSheetOpen : sidebarCollapsed}
          onToggleCollapse={() => (phone ? setListSheetOpen((v) => !v) : setSidebarCollapsed((v) => !v))}
          searchQuery={searchQuery}
          onSearchChange={setSearchQuery}
          searchInputRef={searchInputRef}
          sortMode={sortMode}
          onSortChange={setSortMode}
          pinned={pinnedSet}
          onTogglePin={togglePinned}
          userLoc={userLoc}
          clockMs={archiveClockMs}
          archive={archive}
          header={
            <>
              <NodeOwnerControl
                user={user}
                ownedCount={ownedNodeRefs.length}
                ownerOnly={ownerOnly}
                loading={authLoading}
                onToggle={onOwnerChange}
              />
              <StatsOverlay
                aircraft={radarAircraft}
                truth={showGroundTruth ? truthOnlyAircraft : []}
                anomalyCount={anomalyCount}
                visible={showStats}
                onToggle={() => setShowStats((v) => !v)}
                clockMs={archiveClockMs}
                archive={archive}
              />
            </>
          }
        />

        <div className="live-map-area">
          <MapLegend
            colorByAlt={colorByAlt}
            showGroundTruth={showGroundTruth}
            truthClasses={truthClassesPresent}
            showIlluminators={showIlluminators}
            hasPlayback={!archive && paused && historyRef.current.length > 0}
            hasArchive={archive}
          />
          <MapContainer
            center={[opening.lat, opening.lon]}
            zoom={opening.z}
            style={{ height: "100%", width: "100%" }}
          >
            <BasemapLayer
              key={tileTheme}
              url={withCartoKey(
                tileTheme === "positron"
                  ? TILES.cartoPositron
                  : tileTheme === "osm"
                    ? TILES.osm
                    : TILES.cartoVoyager,
              )}
            />

            <ViewportTracker onChange={handleViewportChange} />
            <IconScaleSync />
            <HashSync
              mode={mode}
              onMove={handleMapMove}
              showRangeRings={showRangeRings}
              selectedHex={selectedHex}
              smoothRef={smoothRef}
            />
            {userLoc && (
              <ScaledCircleMarker
                center={[userLoc.lat, userLoc.lon]}
                radius={7}
                pathOptions={{ color: LANE_MN_ADSB, fillColor: LANE_MN_ADSB, fillOpacity: 0.7, weight: 2 }}
                interactive={false}
              />
            )}
            <InvalidateSizeOnResize />
            <WorldWrap />
            <MapClickClear onClear={handleMapClick} />
            <FitBounds aircraft={radarAircraft} nodes={nodes} selectedHex={selectedHex} focusNonce={focusNonce} skipInitialFit={skipInitialFit} />
            <LocateControl location={userLoc} onLocate={locateMe} />
            <FollowController followSelected={followSelected} selectedHex={selectedHex} smoothRef={smoothRef} onDisengage={() => setFollowSelected(false)} />

            {/* Coverage zones — memoized, only re-renders on nodes/showCoverage change */}
            <CoverageLayer visibleNodes={visibleNodes} showCoverage={showCoverage} />

            {/* Node markers — uses full `nodes` list (not viewport-culled) so the
                site grouping is redone only every 30s when node data refreshes,
                never on pan/zoom.  A selection change re-renders the layer (the
                popup's Show/Hide label reads it) but reuses the memoised
                grouping, and the map wrapper leaves unchanged markers alone.
                SVG circles all share one composited layer — no per-element pan cost. */}
            <NodeMarkersLayer visibleNodes={nodes} onSelectNode={handleSelectNode} selectedNodeRef={selectedNodeRef} />

            {/* Illuminators (TX towers our nodes use) — off by default, deduped per transmitter */}
            <IlluminatorsLayer visibleNodes={nodes} showIlluminators={showIlluminators} />

            {/* Selected node: detection cone + TX tower + aircraft highlights */}
            {selectedNodeRef && (() => {
              const sn = visibleNodes.find((n) => n.node_ref === selectedNodeRef) || nodes.find((n) => n.node_ref === selectedNodeRef);
              if (!sn) return null;
              const hasEmpirical = Array.isArray(sn.empirical_polygon) && sn.empirical_polygon.length >= 3;
              // Find aircraft detected by this node (those whose node_ref matches)
              const nodeAircraft = radarAircraft.filter((ac) => ac.node_ref === selectedNodeRef);
              return (
                <>
                  {/* Empirical detection area — soft-edged and strokeless for the
                      same reason as the always-on CoverageLayer (see the note
                      there): the region is measured but approximate, so no
                      outline may assert an edge the calibration never fixed.
                      Selecting a node must not sharpen what the always-on layer
                      deliberately blurs.  The fill carries the prominence the
                      dropped 2 px stroke used to: 0.30 against the always-on
                      0.14, and the two simply stack when coverage is on. */}
                  {hasEmpirical && (
                    <Polygon
                      positions={sn.empirical_polygon}
                      // className stays top-level — see the CoverageLayer note
                      className="coverage-fuzzy"
                      pathOptions={{
                        color: COVERAGE,
                        fillColor: COVERAGE,
                        fillOpacity: 0.30,
                        weight: 0,
                      }}
                      interactive={false}
                    />
                  )}
                  {/* No theoretical cone here either: selecting a node used to
                      draw its declared Yagi sector, faint behind the measured
                      area and at full strength when there was none — so the
                      node with the LEAST evidence got the boldest wedge.  A
                      node with nothing measured now shows its marker, its
                      transmitter and its detections, and no area at all. */}
                  {/* TX tower marker */}
                  {sn.tx_lat && sn.tx_lon && (
                    <ScaledCircleMarker
                      center={[sn.tx_lat, sn.tx_lon]}
                      radius={8}
                      scaleWeight
                      pathOptions={{ color: WARN, weight: 2.5, fillColor: SELECTED, fillOpacity: 0.7 }}
                      bubblingMouseEvents={false}
                    >
                      <Popup><strong>TX Tower</strong><br />{sn.tx_lat.toFixed(4)}, {sn.tx_lon.toFixed(4)}</Popup>
                    </ScaledCircleMarker>
                  )}
                  {/* RX→TX baseline — connects the PUBLISHED rx anchor to the
                      licensed transmitter, so it discloses nothing the feed
                      doesn't.  Guarded like the TX marker above: without it a
                      node whose tx defaults to (0, 0) drew a line to null
                      island across half the map. */}
                  {validLatLon(sn.tx_lat, sn.tx_lon) && (
                    <Polyline
                      positions={[[sn.rx_lat, sn.rx_lon], [sn.tx_lat, sn.tx_lon]]}
                      pathOptions={{ color: WARN, weight: 1.5, opacity: 0.6, dashArray: "4 6" }}
                      interactive={false}
                    />
                  )}
                  {/* Highlight arcs/markers for aircraft detected by this node */}
                  {nodeAircraft.map((ac) => {
                    if (Array.isArray(ac.ambiguity_arc) && ac.ambiguity_arc.length >= 2) {
                      return (
                        <Polyline
                          key={`node-det-${ac.hex}`}
                          positions={ac.ambiguity_arc}
                          pathOptions={{ color: SELECTED, weight: 5, opacity: 0.55, lineCap: "round" }}
                          interactive={false}
                        />
                      );
                    }
                    if (ac.lat && ac.lon) {
                      return (
                        <ScaledCircleMarker
                          key={`node-det-${ac.hex}`}
                          center={[ac.lat, ac.lon]}
                          radius={12}
                          pathOptions={{ color: SELECTED, weight: 2, fillOpacity: 0, dashArray: "4 4" }}
                          interactive={false}
                        />
                      );
                    }
                    return null;
                  })}
                </>
              );
            })()}

            {/* Contributing node highlights — shown when a multinode-solved aircraft is selected */}
            {selectedAc?.multinode && Array.isArray(selectedAc.contributing_node_refs) &&
              selectedAc.contributing_node_refs.map((nodeRef) => {
                const cn = nodes.find((n) => n.node_ref === nodeRef);
                if (!cn) return null;
                const hasEmpirical = Array.isArray(cn.empirical_polygon) && cn.empirical_polygon.length >= 3;
                return (
                  <React.Fragment key={`contrib-group-${nodeRef}`}>
                    {/* Coverage area — the measured polygon, with the same soft,
                        strokeless edge as the always-on CoverageLayer (see the note
                        there).  Fill raised to 0.18 to replace the prominence of the
                        dropped 1.5 px stroke.  A contributing node with nothing
                        measured contributes no area: it keeps the ring and the line
                        to the aircraft, which is what says it contributed. */}
                    {hasEmpirical && (
                      <Polygon
                        positions={cn.empirical_polygon}
                        // className stays top-level — see the CoverageLayer note
                        className="coverage-fuzzy"
                        pathOptions={{
                          color: LANE_MN_DARK,
                          fillColor: LANE_MN_DARK,
                          fillOpacity: 0.18,
                          weight: 0,
                        }}
                        interactive={false}
                      />
                    )}
                    {/* Prominent node marker ring.  Scaled like the node glyph
                        it encloses (the glyph follows the CSS variable, the ring
                        its radius prop) so the two stay concentric at every zoom. */}
                    <ScaledCircleMarker
                      center={[cn.rx_lat, cn.rx_lon]}
                      radius={14}
                      scaleWeight
                      pathOptions={{ color: LANE_MN_DARK, weight: 3, fillColor: LANE_MN_DARK, fillOpacity: 0.25 }}
                      interactive={false}
                    />
                    {/* Connection line from aircraft to contributing node */}
                    {selectedAc.lat && selectedAc.lon && (
                      <Polyline
                        positions={[[selectedAc.lat, selectedAc.lon], [cn.rx_lat, cn.rx_lon]]}
                        pathOptions={{ color: LANE_MN_DARK, weight: 1.5, opacity: 0.5, dashArray: "6 4" }}
                        interactive={false}
                      />
                    )}
                  </React.Fragment>
                );
              })
            }

            {/* GT debug — when a simulated (ground-truth) object is selected,
                 ring every node currently detecting it and link them to the
                 object.  Mirrors the multinode contributing-node treatment;
                 amber to match the single-node detection highlight. */}
            {selectedAc?._isTruth && validLatLon(selectedAc.lat, selectedAc.lon) &&
              selectedTruthDetectingNodes.map((nodeRef) => {
                const dn = nodes.find((n) => n.node_ref === nodeRef);
                if (!dn) return null;
                return (
                  <React.Fragment key={`gt-det-${nodeRef}`}>
                    <ScaledCircleMarker
                      center={[dn.rx_lat, dn.rx_lon]}
                      radius={14}
                      scaleWeight
                      pathOptions={{ color: SELECTED, weight: 3, fillColor: SELECTED, fillOpacity: 0.25 }}
                      interactive={false}
                    />
                    <Polyline
                      positions={[[selectedAc.lat, selectedAc.lon], [dn.rx_lat, dn.rx_lon]]}
                      pathOptions={{ color: SELECTED, weight: 1.5, opacity: 0.6, dashArray: "6 4" }}
                      interactive={false}
                    />
                  </React.Fragment>
                );
              })
            }

            {/* Single-node selection — highlight the source node + connect to
                 aircraft.  Mirrors the multinode block above but for the
                 90 % of tracks that come from a single radar node. */}
            {selectedAc && !selectedAc.multinode && selectedAc.node_ref && (() => {
              const sn = nodes.find((n) => n.node_ref === selectedAc.node_ref);
              if (!sn) return null;
              return (
                <>
                  <ScaledCircleMarker
                    center={[sn.rx_lat, sn.rx_lon]}
                    radius={14}
                    scaleWeight
                    pathOptions={{ color: SELECTED, weight: 3, fillColor: SELECTED, fillOpacity: 0.25 }}
                    interactive={false}
                  />
                  {selectedAc.lat && selectedAc.lon && (
                    <Polyline
                      positions={[[selectedAc.lat, selectedAc.lon], [sn.rx_lat, sn.rx_lon]]}
                      pathOptions={{ color: SELECTED, weight: 1.5, opacity: 0.6, dashArray: "6 4" }}
                      interactive={false}
                    />
                  )}
                </>
              );
            })()}

            {/* Per-aircraft trails for every visible target — imperative canvas
                 layer that subscribes to frontendTrailsRef.  Excludes the
                 selected aircraft, which gets the prominent gradient trail
                 rendered below from the same buffer source. */}
            {showTrails && (
              <AircraftTrailsLayer
                visibleAircraftRef={visibleAircraftRef}
                frontendTrailsRef={frontendTrailsRef}
                solveTrailsRef={solveTrailsRef}
                smoothRef={smoothRef}
                selectedHex={selectedHex}
              />
            )}

            {/* 68% position-uncertainty disc around each multi-node solve. */}
            {showUncertainty && (
              <SolveUncertaintyLayer visibleAircraftRef={visibleAircraftRef} colorByAlt={colorByAlt} selectedHexRef={selectedHexRef} clockRef={archiveClockRef} />
            )}

            {/* Selected trail — gradient fade; dashed for arc-type tracks */}
            {showTrails && selectedTrail.body.length >= 2 && (() => {
              const isArcTrack = selectedAc?.position_source === POSITION_SOURCE_ARC_ONLY;
              return buildTrailSegments(selectedTrail.body).map((seg, i) => (
                <Polyline
                  key={`trail-${selectedHex}-seg${i}`}
                  positions={seg.positions}
                  pathOptions={{
                    color: WARN,
                    weight: seg.weight,
                    opacity: isArcTrack ? seg.opacity * 0.6 : seg.opacity,
                    lineCap: "round",
                    lineJoin: "round",
                    dashArray: isArcTrack ? TRAIL_DASH : undefined,
                  }}
                  interactive={false}
                />
              ));
            })()}
            {/* Dashed continuation of a dark selection's trail: the newest
                 solves the centred average cannot reach, then the live icon.
                 Full weight of the gradient's bright end so it reads as the
                 same line, dashed because those points are un-averaged. */}
            {showTrails && selectedTrail.head.length >= 2 && (
              <Polyline
                positions={selectedTrail.head}
                pathOptions={{
                  color: WARN,
                  weight: 3.5,
                  opacity: 0.7,
                  lineCap: "round",
                  lineJoin: "round",
                  dashArray: TRAIL_DASH,
                }}
                interactive={false}
              />
            )}

            {/* Detection arcs — imperative Leaflet layer, 4Hz opacity fade, sourced from raw WS buffer */}
            {showArcs && (
              <DetectionArcs arcsBufferRef={arcsBufferRef} selectedHex={selectedHex} onSelect={handleSelectAircraft} onSelectNode={handleSelectNode} nodesByRefRef={nodesByRefRef} archived={archive} nowMs={archive ? () => mapNowMs(archiveClockRef.current) : undefined} />
            )}
            {/* Claimed single-node ADS-B arcs — a screen-length section of the
                 claiming node's locus, drawn under the plane icon. Shares the
                 showArcs toggle: both answer "where does this node's delay
                 measurement put the target". */}
            {showArcs && (
              <ClaimedArcs aircraftRef={visibleAircraftRef} onSelect={handleSelectAircraft} />
            )}
            {/* In-beam-no-detection diagnostic — red dashed lines from a node's RX to any
                 ADS-B aircraft sitting inside its beam that the node is NOT currently detecting. */}
            {/* Not in archive mode, where the truth is archived ADS-B traffic:
                 replayed solves key their detections by their own hex, never
                 an aircraft's, so every aircraft inside a node's coverage
                 would be flagged, and the coverage is the node's today. */}
            {showInBeamDiag && !archive && (
              <InBeamDiagnostic detectionsRef={detectionsRef} groundTruthRef={groundTruthRef} nodesByRefRef={nodesByRefRef} smoothRef={smoothRef} />
            )}
            {/* Aircraft position markers — radar-detected aircraft rendered as airplane icons.
                 Color encodes the lane the position came from: blue=single-node ADS-B,
                 cyan=multi-node with ADS-B, violet=multi-node dark, teal=ADS-B-seeded solver.
                 Single-node arc-only tracks get NO plane marker: their lat/lon is just the
                 arc-midpoint estimate (the aircraft is somewhere along the visible arc), and
                 users mistook the icon position for the actual location.  The detection arc
                 rendered by DetectionArcs is their only map presence; selecting them from the
                 list still highlights the arc and centers the map on the midpoint.
                 Unassociated solver_single_node tracks (an arc-less frame of the same
                 single-node geometry) are hidden for the same reason: a lone node's LM solve
                 is underdetermined, and drawing it as a plane painted short-lived ghost
                 aircraft wherever clutter promoted a track.  They stay in the list as
                 Solver·1N rows.
                 A track that has dead-reckoned past its lane's drift budget is handled by
                 drIconState: the assisted lane, which re-solves every ~3 s, loses its icon —
                 the drawn position is no longer evidence of where the aircraft is — while a
                 DARK solve keeps a degraded "stale solve" icon, because a missed solve is
                 ordinary and hiding it would claim the track was never solved.  A dark solve
                 that has gone DR_ICON_MAX_AGE_DARK_S = 12 s without re-solving loses its icon
                 whatever its drift: past that age 15% of dark entries are more than 5 km from
                 any aircraft, so the entry is a lost track rather than a stale solve.
                 A selected aircraft always keeps an icon (degraded if over budget), matching
                 the viewport cull's selected-hex bypass.  Either way the track stays tracked
                 everywhere else, so the next real solve restores the solid icon. */}
            {visibleAircraft.map((ac) => {
              if (!hasIcon(ac)) return null;
              const isSelected = ac.hex === selectedHex;
              const drState = drIconState(ac, markerNow, isSelected);
              if (drState === "hidden") return null;
              return (
                <AircraftMarker
                  key={`icon-${ac.hex}`}
                  ac={ac}
                  isSelected={isSelected}
                  isStale={drState === "stale"}
                  showLabels={showLabels}
                  colorByAlt={colorByAlt}
                  onSelect={handleSelectAircraft}
                  markerRegistry={markerRegistryRef.current}
                />
              );
            })}

            {/* Anomaly flag rings — pulsing red circle around flagged aircraft.
                 Follows the icon's drift gate: a ring with no plane inside it
                 reads as a phantom target. */}
            {visibleAircraft
              .filter((ac) =>
                anomalyHexesRef.current.has(ac.ground_truth_hex || ac.hex) &&
                ac.lat && ac.lon &&
                drIconState(ac, markerNow, ac.hex === selectedHex) !== "hidden"
              )
              .map((ac) => (
                <ScaledCircleMarker
                  key={`anomaly-${ac.hex}`}
                  center={[ac.lat, ac.lon]}
                  radius={16}
                  scaleWeight
                  // className stays top-level — see the CoverageLayer note
                  className="anomaly-ring"
                  pathOptions={{
                    color: ANOMALY,
                    weight: 2.5,
                    fillOpacity: 0,
                    dashArray: "5 5",
                  }}
                  interactive={false}
                />
              ))}

            {/* Ground-truth-only markers — single canvas layer, O(1) DOM regardless of count */}
            {showGroundTruth && (
              <GroundTruthCanvasLayer
                aircraft={visibleTruthOnlyAircraft}
                onSelect={handleSelectAircraft}
                selectedHex={selectedHex}
              />
            )}

            {/* Matched GT overlay — shows GT dots + error lines for radar aircraft with GT match.
                Not in archive mode: a replayed solve names no ground_truth_hex,
                and pairing one with the archived snapshot nearest it would draw
                the seconds between the two (a 10 s snapshot cadence, the fix's
                own age, the solve's) as kilometres of error. */}
            {showGroundTruth && !archive && (
              <MatchedGroundTruthLayer
                radarAircraftRef={radarAircraftRef}
                groundTruthRef={groundTruthRef}
                smoothRef={smoothRef}
                nodesByRefRef={nodesByRefRef}
              />
            )}

            {/* MLAT (multinode) solver verification — magenta truth dots + pink error lines */}
            {/* Gated on ground truth, like the node range layer: this polls
                /api/test/mlat-verification and draws truth-vs-solver error
                lines, which mean nothing without truth. Truth exists only on a
                synthetic feed, so the public /map never makes the request.
                Nor does archive mode, whose truth is archived ADS-B traffic:
                the verification is the live solver's, now, and would be drawn
                against the replayed instant. */}
            {showGroundTruth && !archive && (
              <MlatVerificationLayer
                groundTruthRef={groundTruthRef}
                smoothRef={smoothRef}
              />
            )}
          </MapContainer>

          <ViewportNotice visible={viewportClipped} />

          <ShortcutHelp visible={showShortcutHelp} truthAvailable={truthAvailable} archive={archive} onClose={() => setShowShortcutHelp(false)} />

          {!archive && paused && historyRef.current.length > 0 && (
            <PlaybackBar
              history={historyRef.current}
              value={seekIndex ?? historyRef.current.length - 1}
              onSeek={handleHistorySeek}
              formatSecondsAgo={formatSecondsAgo}
            />
          )}

          {/* Where the live PlaybackBar sits: in archive mode the archive is
              the history, and this bar its scrubber. */}
          {archive && (
            <ArchiveBar
              clockMs={replay.clockMs}
              playing={replay.playing}
              atLiveEdge={replay.atLiveEdge}
              clamp={replay.clamp}
              rate={replay.rate}
              windowRange={replay.windowRange}
              status={replay.status}
              error={replay.error}
              refusal={replay.refusal}
              truncated={replay.truncated}
              count={replay.count}
              trackCount={replay.trackCount}
              availability={availability}
              onTogglePlay={toggleReplay}
              onStep={replay.step}
              onRate={replay.setRate}
              onSeek={replay.seek}
              onJumpToNow={jumpToNow}
              onRetry={replay.retry}
              arcs={replay.arcs}
              adsb={replay.adsb}
            />
          )}
        </div>

        {selectedAc && (
          <AircraftDetailPanel
            ac={selectedAc}
            onClose={() => setSelectedHex(null)}
            groundTruth={groundTruthRef.current}
            trails={trailsRef.current}
            computeError={computeError}
            detectingNodes={selectedTruthDetectingNodes}
            nodeLabelFor={nodeLabelFor}
            archive={archive}
          />
        )}
      </div>
    </div>
  );
}
