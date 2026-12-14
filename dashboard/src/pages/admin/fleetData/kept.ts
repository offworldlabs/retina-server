/**
 * The fleet pages' last answers, kept in the browser's memory so a page
 * opened again shows at once what it showed last, while it asks the server
 * afresh as it always has.
 *
 * Nothing is asked of the server that was not asked before: a page still
 * makes its requests when it opens, on its timer and after a save, and the
 * fresh answer replaces the kept one as soon as it lands. What is kept is
 * gone when the tab is reloaded or closed.
 */

import { useState } from "react";
import { usePolling, type Polled } from "../../../hooks/usePolling";

/** How long an answer is worth showing while the fresh one is on its way. */
export const KEPT_MS = 10 * 60_000;

const kept = new Map<string, { data: unknown; at: Date }>();

/** Forget every kept answer, so a test opens its page as for the first time. */
export function forgetKept(): void {
  kept.clear();
}

/**
 * usePolling, with the last answer under `name` shown until the first fresh
 * one lands. `name` says which page's answer it is, and with `key` which of
 * its views: one name and key always hold the same shape of data.
 */
export function useKeptPolling<T>(
  name: string,
  fetcher: () => Promise<T>,
  every: number,
  key: string | number = "",
  onAccepted?: (data: T) => void,
): Polled<T> {
  const slot = `${name}\u0000${key}`;
  const polled = usePolling<T>(fetcher, every, key, (data) => {
    kept.set(slot, { data, at: new Date() });
    onAccepted?.(data);
  });
  // Read once for each slot, when the page opens on it: an answer that lands
  // later is the hook's own, and is shown from there.
  const [opened, setOpened] = useState<{ slot: string; before: { data: unknown; at: Date } | null }>(() => ({
    slot,
    before: recall(slot),
  }));
  if (opened.slot !== slot) setOpened({ slot, before: recall(slot) });
  const before = opened.slot === slot ? opened.before : null;
  // Shown until this view's own answer lands, and kept on screen if the
  // request for it fails with nothing else to show. While a view's answer is
  // fetched the hook holds the last view's; where this one has an answer
  // kept, that is the one to show.
  if (before && (polled.pending || polled.data === null)) {
    return { ...polled, data: before.data as T, updatedAt: before.at, loading: false };
  }
  return polled;
}

function recall(slot: string): { data: unknown; at: Date } | null {
  const entry = kept.get(slot);
  return entry && Date.now() - entry.at.getTime() <= KEPT_MS ? entry : null;
}
