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
    allow: (nodeId: string, heldKey: string | null) => api.allowMyNodeReregistration(nodeId, heldKey),
    cancel: (nodeId: string) => api.cancelMyNodeReregistration(nodeId),
  },
  admin: {
    intro: "A registered node registers again only once its owner or an administrator allows it.",
    read: (nodeId: string) => api.adminNodeReregistration(nodeId),
    allow: (nodeId: string, heldKey: string | null) => api.allowAdminNodeReregistration(nodeId, heldKey),
    cancel: (nodeId: string) => api.cancelAdminNodeReregistration(nodeId),
  },
};

/** What the card says of the held attempt's proof of the node's key. */
const PROOFS = {
  same_key: "It proved the key it registered with before.",
  new_key: "It proved a new key, as after a reflash.",
  none: "It did not prove its key, as with older node software.",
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
 *  attempt and its proof of the node's key, the approval in force, and the
 *  buttons that give one or cancel it. Both show while the approval does not let
 *  the held attempt in, and allowing then replaces it. Neither button asks
 *  first, since an approval can be cancelled and given again. */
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
      if (e instanceof HttpError && e.status === 409) {
        // The page showed an attempt since replaced, so read the present one.
        setError(e.message);
        await routes.read(nodeId).then(setChanged, () => {});
      } else {
        setError(`${failure}: ${(e as Error).message}`);
      }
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
              {status.held_proof && <p>{PROOFS[status.held_proof]}</p>}
              {status.held_proof === "none" && status.needs_proof && (
                <p>This node has to prove its key to register. Update its software first.</p>
              )}
              {status.approval && (
                <p>Re-registration allowed until <Time at={status.approval.expires_at} />.</p>
              )}
              {status.approval && !status.approval.for_held && (
                <p>The approval is for an earlier attempt, not this one.</p>
              )}
            </div>
            {error && <Notice tone="error">{error}</Notice>}
            <div className="btn-row">
              {!status.approval?.for_held && (
                <button
                  key="allow"
                  ref={button}
                  type="button"
                  className="btn btn-primary"
                  disabled={busy}
                  onClick={() => send((id) => routes.allow(id, status.held_key), "Could not allow re-registration")}
                >
                  Allow re-registration
                </button>
              )}
              {status.approval && (
                <button
                  key="cancel"
                  ref={status.approval.for_held ? button : undefined}
                  type="button"
                  className="btn btn-secondary"
                  disabled={busy}
                  onClick={() => send(routes.cancel, "Could not cancel the approval")}
                >
                  Cancel approval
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
