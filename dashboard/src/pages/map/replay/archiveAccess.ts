/* ------------------------------------------------------------------ */
/*  Archive replay: the archive answers only an account with API      */
/*  access. A visitor with no session, or an account without access,  */
/*  is refused by every read alike, so the first refusal ends the     */
/*  asking for that stay in archive mode and the bar says why.        */
/* ------------------------------------------------------------------ */

import { accessRefusal } from "../../../components/AccessRequired";
import { describeFailure } from "../../../utils/requestFailure";

/**
 * Why the archive is closed to this visitor. "signed-out": the read carried no
 * session (a 401). "no-access": the account it carried has no API access (a
 * 403 that names why), with the server's own sentence.
 */
export type ArchiveRefusal = { kind: "signed-out" } | { kind: "no-access"; message: string };

/** What the bar says to a visitor with no session; the server's sentence serves an account without access. */
export const SIGNED_OUT_MESSAGE = "Archive replay needs a signed-in account with API access.";

/**
 * The refusal `err` is, or null for any other failure: a 403 that names no
 * reason (a proxy's, say) is an ordinary failed request, and a 429 is waited
 * out as it always was.
 */
export function archiveRefusalOf(err: unknown): ArchiveRefusal | null {
  if (describeFailure(err).kind === "unauthorized") return { kind: "signed-out" };
  const message = accessRefusal(err);
  return message === null ? null : { kind: "no-access", message };
}

/** The sentence the bar shows for `refusal`. */
export function refusalMessage(refusal: ArchiveRefusal): string {
  return refusal.kind === "signed-out" ? SIGNED_OUT_MESSAGE : refusal.message;
}
