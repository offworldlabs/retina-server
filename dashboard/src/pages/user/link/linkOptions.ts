import type { LinkableDesktop, LinkChoice, LinkRequest } from "../../../types";
import { formatRelativeTime } from "../../../utils/format";
import { codeLetters, grouped, isCode } from "../../../utils/signInCode";

/** `text` as the app shows a code, WDJB-MJHT, or null when it can't be one. A
 *  mailed code can have sixteen letters, a computer's always has eight. */
export function linkCode(text: string): string | null {
  const letters = codeLetters(text);
  return letters.length === 8 && isCode(letters) ? grouped(letters) : null;
}

/** One thing the computer can become. */
export interface LinkOption {
  key: string;
  choice: LinkChoice;
  /** The node it becomes, null for a new one. */
  node: LinkableDesktop | null;
}

export interface LinkOptions {
  /** The nodes this very computer has been before. */
  same: LinkOption[];
  /** A node of its own, null when the account has no room for one. */
  fresh: LinkOption | null;
  /** The account's other desktops, whose place it can take. */
  replace: LinkOption[];
  /** What pressing link means before the owner has said anything; null when
   *  they have to say. */
  preselected: LinkOption | null;
}

const NEW: LinkOption = { key: "new", choice: "new", node: null };

/**
 * What the owner can answer to `request`.
 *
 * A computer seen before and offline now is most likely the same one, so that
 * is preselected. While its node is running this may be a second or a copied
 * computer, and calling it the same would stop the one that runs: only the
 * owner can say.
 */
export function linkOptions(request: LinkRequest): LinkOptions {
  if (request.blocked) return { same: [], fresh: null, replace: [], preselected: null };
  const as = (choice: LinkChoice) => (node: LinkableDesktop) => ({ key: `${choice}:${node.node_id}`, choice, node });
  const same = request.recognised.map(as("same"));
  const fresh = request.limit_reached ? null : NEW;
  const only = same.length === 1 && same[0].node.online === false ? same[0] : null;
  return { same, fresh, replace: request.replaceable.map(as("replace")), preselected: same.length ? only : fresh };
}

export function desktopName(node: LinkableDesktop): string {
  return node.name || node.node_id;
}

/** Whether the node is running, or when it last did. By date where this
 *  browser's clock is wrong, which a span of time would repeat. */
export function lastHeard(node: LinkableDesktop, clockRight: boolean): string {
  if (node.online) return "Running now";
  if (!node.last_seen_at) return "Never heard from";
  const when = clockRight ? formatRelativeTime(node.last_seen_at) : new Date(node.last_seen_at).toLocaleDateString();
  return `Last heard ${when}`;
}

/** How long the code is still good, in ms. Null when `now` can't be right: the
 *  server has only just called the code live, so its end is ahead, and no
 *  further than a code lasts. */
export function timeLeft(request: LinkRequest, now: number): number | null {
  const end = Date.parse(request.expires_at);
  const left = end - now;
  return left > 0 && left <= end - Date.parse(request.requested_at) ? left : null;
}

/** "1 minute", "12 minutes". */
export function count(n: number, unit: string): string {
  return `${n} ${unit}${n === 1 ? "" : "s"}`;
}
