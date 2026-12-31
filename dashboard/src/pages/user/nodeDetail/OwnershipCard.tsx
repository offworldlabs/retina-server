import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { HttpError } from "@retina/shared";
import { api } from "../../../api/client";
import { Notice } from "../../../components/Notice";
import type { OwnedNode } from "../../../types";

/** How the node left the owner's account: released from this card, or unlinked
 *  from it where it is a computer, or found gone already, when the server
 *  answers 404 because the node was released or reassigned elsewhere. Either
 *  way it is no longer theirs. */
export type Release = "released" | "unlinked" | "gone";

interface Props {
  node: OwnedNode;
  /** Where its radar page is: the route's ref, should the node carry none. */
  nodeRef: string;
  onReleased: (release: Release) => void;
}

/** Giving a node up, which asks first. `done` is what to report once the
 *  server has let go of it, and `failure` what to say of an error with no
 *  message of its own. */
function useRelease(nodeId: string, onReleased: Props["onReleased"], done: Release, failure: string) {
  const [confirming, setConfirming] = useState(false);
  const [releasing, setReleasing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function release() {
    setReleasing(true);
    setError(null);
    try {
      await api.releaseNode(nodeId);
    } catch (e) {
      if (e instanceof HttpError && e.status === 404) {
        onReleased("gone");
        return;
      }
      setError((e as Error).message || failure);
      setReleasing(false);
      return;
    }
    // The page takes this card down with the rest of the owner's view.
    onReleased(done);
  }

  return {
    confirming,
    releasing,
    error,
    release,
    ask: () => setConfirming(true),
    keep: () => {
      setConfirming(false);
      setError(null);
    },
  };
}

/** The answer to the question asked before a node is given up. */
function ConfirmButtons({ hold, yes, busy }: { hold: ReturnType<typeof useRelease>; yes: string; busy: string }) {
  return (
    <div className="btn-row">
      <button type="button" className="btn btn-danger" onClick={hold.release} disabled={hold.releasing}>
        {hold.releasing ? busy : yes}
      </button>
      <button type="button" className="btn btn-secondary" onClick={hold.keep} disabled={hold.releasing}>
        Keep it
      </button>
    </div>
  );
}

/** A computer is unlinked rather than released: nobody else can claim it, and
 *  only its app can link it again. */
function UnlinkCard({ node, onReleased }: Pick<Props, "node" | "onReleased">) {
  const hold = useRelease(node.node_id, onReleased, "unlinked", "Could not unlink this computer. Try again.");
  const question = useRef<HTMLParagraphElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const asked = useRef(false);

  // Each of the two takes the other's place, so focus follows: to the question
  // as it is asked, and back to the button once it is dismissed.
  useEffect(() => {
    if (hold.confirming) question.current?.focus();
    else if (asked.current) button.current?.focus();
    asked.current = hold.confirming;
  }, [hold.confirming]);

  return (
    <div className="card node-ownership">
      <div className="card-header"><h3>Unlink</h3></div>
      <div className="card-body stack">
        <p className="muted">
          Unlinking takes this node off your account. The computer stops sending, and its app offers to link again. You
          can link it back later from the same computer and account, with its name and history.
        </p>
        {hold.error && <Notice tone="error">{hold.error}</Notice>}
        {hold.confirming ? (
          <>
            <p ref={question} tabIndex={-1} className="node-unlink-question">
              <strong>Unlink this computer?</strong> It leaves your account and stops sending straight away.
            </p>
            <ConfirmButtons hold={hold} yes="Yes, unlink it" busy="Unlinking…" />
          </>
        ) : (
          <div className="btn-row">
            <button ref={button} type="button" className="btn btn-secondary" onClick={hold.ask}>
              Unlink this computer
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

/** The owner's hold on the node, and handing it back. Releasing is here rather
 *  than on a list page because it wants the node named in front of it, and it
 *  asks first, as removing a radar does on its own page. */
export function OwnershipCard({ node, nodeRef, onReleased }: Props) {
  const hold = useRelease(node.node_id, onReleased, "released", "Could not release this node. Try again.");

  if (node.desktop) return <UnlinkCard node={node} onReleased={onReleased} />;

  if (node.polled) {
    // Removing a polled radar retires it rather than handing it back, and its
    // own page says so.
    return (
      <div className="card node-ownership">
        <div className="card-header"><h3>Ownership</h3></div>
        <div className="card-body stack">
          <p>
            You registered this stock blah2 radar by its address. Change the address or remove it
            on <Link to={`/radars/${node.node_ref || nodeRef}`}>its radar page</Link>.
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="card node-ownership">
      <div className="card-header"><h3>Ownership</h3></div>
      <div className="card-body stack">
        <p>
          {node.claimed_with
            ? <>Claimed with <strong>{node.claimed_with}</strong>.</>
            : <>This node was assigned to you rather than claimed with an email address.</>}
        </p>
        <p className="muted">
          Releasing hands it back so its next owner can claim it. You stop seeing its unpublished
          data straight away, and the node learns within a minute.
        </p>
        {hold.error && <Notice tone="error">{hold.error}</Notice>}
        {hold.confirming ? (
          <>
            <p><strong>Release this node?</strong> Whoever claims it next becomes its owner.</p>
            <ConfirmButtons hold={hold} yes="Yes, release it" busy="Releasing…" />
          </>
        ) : (
          <div className="btn-row">
            <button type="button" className="btn btn-secondary" onClick={hold.ask}>
              Release this node
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

/** What the Ownership card says once the node has left the account, in place
 *  of the controls the server now answers 404 for. */
export function ReleasedCard({ release }: { release: Release }) {
  // The button that was pressed has gone with the controls, so focus comes
  // here: a keyboard keeps its place, and a screen reader reads the outcome.
  const note = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    note.current?.focus();
  }, []);
  return (
    <div className="card node-ownership">
      <div className="card-header"><h3>Ownership</h3></div>
      <div className="card-body stack">
        <p ref={note} tabIndex={-1} className="card-note node-release-note" role="status">
          {release === "released" && "Released. "}
          {release === "unlinked" && "Unlinked. "}This node is no longer on your account.{" "}
          {release === "unlinked" && "To bring it back, link it again from the app on that computer. "}
          <Link to="/overview">Go to My Nodes</Link>
        </p>
      </div>
    </div>
  );
}
