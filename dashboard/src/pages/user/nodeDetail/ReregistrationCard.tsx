import { useEffect, useId, useRef, useState } from "react";
import { HttpError } from "@retina/shared";
import { api } from "../../../api/client";
import { FetchNotice, Notice } from "../../../components/Notice";
import { useFetch } from "../../../hooks/usePolling";
import type { ReregistrationStatus } from "../../../types";

/** What the card says and asks on each surface. */
const SURFACES = {
  owner: {
    intro: "If you reflash this node, allow it here so it can register again.",
    read: (nodeId: string) => api.myNodeReregistration(nodeId),
    allow: (nodeId: string) => api.allowMyNodeReregistration(nodeId),
    cancel: (nodeId: string) => api.cancelMyNodeReregistration(nodeId),
  },
  admin: {
    intro: "A registered node registers again only once its owner or an administrator allows it.",
    read: (nodeId: string) => api.adminNodeReregistration(nodeId),
    allow: (nodeId: string) => api.allowAdminNodeReregistration(nodeId),
    cancel: (nodeId: string) => api.cancelAdminNodeReregistration(nodeId),
  },
};

/** The status, or null where the read answers 404: the caller is not the node's
 *  verified owner, or no node is registered under the id. */
async function unlessNotFound(read: Promise<ReregistrationStatus>): Promise<ReregistrationStatus | null> {
  try {
    return await read;
  } catch (e) {
    if (e instanceof HttpError && e.status === 404) return null;
    throw e;
  }
}

function Time({ at }: { at: number }) {
  const when = new Date(at * 1000);
  return <time dateTime={when.toISOString()}>{when.toLocaleString()}</time>;
}

/** Lets a registered node register again, as after a reflash: the latest held
 *  attempt, and the approval in force or the button that gives one. Allowing
 *  and cancelling ask nothing first, since each undoes the other. */
export function ReregistrationCard({ nodeId, surface }: { nodeId: string; surface: "owner" | "admin" }) {
  const routes = SURFACES[surface];
  const polled = useFetch(() => unlessNotFound(routes.read(nodeId)), `${surface}:${nodeId}`);
  // The server's answer to the last change, which supersedes the first read.
  const [changed, setChanged] = useState<ReregistrationStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const headingId = useId();

  const root = useRef<HTMLElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const refocus = useRef(false);

  // The button pressed was disabled, and replaced if the change went through, so
  // focus goes to the one in its place, unless the user has moved on elsewhere.
  useEffect(() => {
    if (!refocus.current) return;
    refocus.current = false;
    const current = document.activeElement;
    if (current && current !== document.body && !root.current?.contains(current)) return;
    button.current?.focus();
  });

  async function send(request: (nodeId: string) => Promise<ReregistrationStatus>, failure: string) {
    setBusy(true);
    setError(null);
    try {
      setChanged(await request(nodeId));
    } catch (e) {
      setError(`${failure}: ${(e as Error).message}`);
    }
    refocus.current = true;
    setBusy(false);
  }

  const status = changed ?? polled.data;
  // Nothing while the first read is out, and nothing after a 404.
  if (!status && !polled.error) return null;

  return (
    <section ref={root} className="card node-reregistration" aria-labelledby={headingId}>
      <div className="card-header"><h3 id={headingId}>Registering again</h3></div>
      <div className="card-body stack">
        {status ? (
          <>
            <p>{routes.intro}</p>
            <div className="card-stack" role="status">
              {status.held_at !== null && (
                <p>This node tried to register again at <Time at={status.held_at} />.</p>
              )}
              {status.approval && (
                <p>Re-registration allowed until <Time at={status.approval.expires_at} />.</p>
              )}
            </div>
            {error && <Notice tone="error">{error}</Notice>}
            <div className="btn-row">
              {status.approval ? (
                <button
                  key="cancel"
                  ref={button}
                  type="button"
                  className="btn btn-secondary"
                  disabled={busy}
                  onClick={() => send(routes.cancel, "Could not cancel the approval")}
                >
                  Cancel approval
                </button>
              ) : (
                <button
                  key="allow"
                  ref={button}
                  type="button"
                  className="btn btn-primary"
                  disabled={busy}
                  onClick={() => send(routes.allow, "Could not allow re-registration")}
                >
                  Allow re-registration
                </button>
              )}
            </div>
          </>
        ) : (
          <FetchNotice polled={polled} what="the re-registration status" />
        )}
      </div>
    </section>
  );
}
