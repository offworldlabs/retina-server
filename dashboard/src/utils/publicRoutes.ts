/**
 * The routes a visitor reaches without signing in.
 *
 * Each one is served by an endpoint that already publishes to anyone — the
 * radar feeds, the ref-keyed leaderboard — or by no endpoint at all. Adding a
 * route here publishes whatever it renders, so the data behind it has to be
 * through the publication boundary first. The Data Explorer is not one: the
 * archive it lists answers only an account with API access, or an owner
 * reading their own nodes' files.
 *
 * The signed-out sidebar reads this list as well: its entries for these paths
 * are live, and every other entry is greyed out until there is a session. The
 * account deletion page has no entry there: the app stores link to it, for
 * people who may no longer have the app.
 */
export const PUBLIC_PATHS: readonly string[] = [
  "/map",
  "/leaderboard",
  "/knowledge",
  "/delete-account",
];

/**
 * Whether `pathname` is open to a caller with no session.
 *
 * The admin surface has none, whatever the path. Its routes are a different
 * tree, but a shared path — `/nodes/:nodeId` exists in both — would otherwise
 * turn an entry added here into a hole in the console.
 */
export function isPublicRoute(pathname: string, isAdmin: boolean): boolean {
  if (isAdmin) return false;
  // The index renders nothing of its own: it forwards to the map.
  if (pathname === "/") return true;
  // First segment only, so a nested route travels with its parent. Split
  // rather than a prefix test: "/mapping" starts with "/map" and would be a
  // different page.
  const first = `/${pathname.split("/").filter(Boolean)[0] ?? ""}`;
  return PUBLIC_PATHS.includes(first);
}
