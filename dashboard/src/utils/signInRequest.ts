/** A sign-in mail asked for: the address it went to, and the handle its code
 *  has to come back with. */
export interface SignInRequest {
  email: string;
  request: string;
}

const KEY = "retina.signInRequest";

/** How long the code in the mail works. */
const LIFETIME_MS = 15 * 60_000;

/**
 * The request, kept for this tab. A phone often drops the page while its
 * reader is in the mail app, and the code is worth nothing without the handle.
 * On its own the handle signs nobody in.
 *
 * Storage throws where it is blocked and when it is full. The card then works
 * as long as it stays open, so each failure here is a request not kept.
 */
export function keepRequest({ email, request }: SignInRequest): void {
  try {
    window.sessionStorage.setItem(KEY, JSON.stringify({ email, request, expires: Date.now() + LIFETIME_MS }));
  } catch {
    /* the open card still holds it */
  }
}

/** The request this tab is waiting on, while its code can still work. */
export function keptRequest(): SignInRequest | null {
  try {
    const kept = JSON.parse(window.sessionStorage.getItem(KEY) ?? "null");
    if (typeof kept?.email !== "string" || typeof kept.request !== "string") return null;
    return kept.expires > Date.now() ? { email: kept.email, request: kept.request } : null;
  } catch {
    return null;
  }
}

/** Drops it: signed in, its code dead, or another address wanted. */
export function forgetRequest(): void {
  try {
    window.sessionStorage.removeItem(KEY);
  } catch {
    /* nothing was kept */
  }
}
