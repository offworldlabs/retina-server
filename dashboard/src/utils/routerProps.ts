/** What the app mounts its router with. Navigations update at once rather than
 *  in a React transition: a sign-out navigates in the same tick as it drops the
 *  identity, and a deferred route change would leave RequireAuth judging the old
 *  page without a session. A transition would also hold the previous page on
 *  screen, not the loading line, while a page's chunk arrives. */
export const ROUTER_PROPS = { useTransitions: false };
