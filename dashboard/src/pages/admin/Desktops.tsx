import { useState } from "react";
import { api } from "../../api/client";
import { DataTable, type ColumnHint } from "../../components/DataTable";
import { FetchNotice, Notice, nothingLoaded } from "../../components/Notice";
import { useAuth } from "../../context/AuthContext";
import { useFetch } from "../../hooks/usePolling";
import type { AdminDesktop, DesktopTrust, NodeEvent } from "../../types";
import { DASH, formatRelativeTime } from "../../utils/format";
import { refusalCode } from "../../utils/requestFailure";
import { DECISION_LABEL, decidedBy } from "./PolledRadars";
import { ProbationEvidence } from "./ProbationEvidence";
import "./probationEvidence.css";

// The last column is the buttons, which the card gives a line of their own.
const HINTS: (ColumnHint | undefined)[] = [
  "title", "primary", "primary", "primary", "primary", "secondary", undefined,
];

const TRUST_LABEL: Record<DesktopTrust, string> = {
  probation: "On probation",
  graduated: "Approved",
};

const HISTORY_LABEL: Record<string, string> = {
  ...DECISION_LABEL,
  graduated: "Approved",
  linked: "Linked",
  linked_again: "Linked again",
  replaced: "Moved to another computer",
  unlinked: "Unlinked",
  moved: "Receiver moved",
  transmitter_changed: "Transmitter changed",
  position_removed: "Position removed",
  two_computers: "Two computers ran as this node, both were stopped",
};

const ACCOUNT_ID = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

/** An event in words: what happened, who did it and when. */
function inWords({ kind, actor, at }: NodeEvent): string {
  const spelled = kind.replace(/_/g, " ");
  const what = HISTORY_LABEL[kind] ?? spelled.charAt(0).toUpperCase() + spelled.slice(1);
  // An actor that is neither an administrator nor an account is the server itself.
  const person = actor.startsWith("admin:") || ACCOUNT_ID.test(actor);
  return `${what} ${person ? `by ${decidedBy(actor)}` : "automatically"}, ${new Date(at).toLocaleString()}`;
}

/** Why a decision was not applied. */
function refused(nodeId: string, error: unknown): string {
  switch (refusalCode(error)) {
    case "epoch_moved":
      return `${nodeId} has changed since this page was read. Look at its evidence again, then decide.`;
    case "no_position":
      return `${nodeId} has no position yet, so it can't be approved.`;
    case "not_linked":
      return `${nodeId} has been unlinked, so there is nothing to approve.`;
  }
  if ((error as { status?: number }).status === 404) return `${nodeId} is no longer there.`;
  return (error as Error).message || "Could not apply the decision. Try again.";
}

function Owner({ owner }: { owner: AdminDesktop["owner"] }) {
  if (!owner) return <>{DASH}</>;
  const email = owner.email ?? DASH;
  // A long address breaks before its "@" rather than mid-word.
  const at = email.indexOf("@");
  const cut = at < 0 ? email.length : at;
  return (
    <>
      {email.slice(0, cut)}
      <wbr />
      {email.slice(cut)}
      {!owner.signed_in && (
        <>
          {" "}
          <span className="badge info">Not signed in yet</span>
        </>
      )}
    </>
  );
}

function History({ events }: { events: NodeEvent[] }) {
  const [latest, ...earlier] = events;
  if (!latest) return <>{DASH}</>;
  return (
    <>
      <div>{inWords(latest)}</div>
      {earlier.length > 0 && (
        <details>
          <summary>{earlier.length} earlier</summary>
          <ul>
            {earlier.map((event, i) => (
              <li key={i}>{inWords(event)}</li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}

/** Linked desktops and the trust decision on each. Like a polled radar, one on
 *  probation never reaches the node list, which reads the public feed. */
export function Desktops() {
  const { desktopLinking } = useAuth();
  const listed = useFetch<AdminDesktop[]>(() => api.adminDesktops());
  const [refusal, setRefusal] = useState<string | null>(null);
  const [deciding, setDeciding] = useState(false);
  const desktops = listed.data ?? [];

  async function decide(desktop: AdminDesktop) {
    const next: DesktopTrust = desktop.trust_state === "graduated" ? "probation" : "graduated";
    const question =
      next === "graduated"
        ? `Approve ${desktop.node_id} at epoch ${desktop.epoch}? Its data will reach the solve, the archive and the public map.`
        : `Return ${desktop.node_id} to probation? Its data will be held back from the solve, the archive and the public map.`;
    if (!window.confirm(question)) return;
    setRefusal(null);
    setDeciding(true);
    try {
      // The epoch on screen: the server refuses it once the desktop has moved on.
      await api.setAdminDesktopTrust(desktop.node_id, next, desktop.epoch);
    } catch (e) {
      setRefusal(refused(desktop.node_id, e));
    } finally {
      setDeciding(false);
      listed.refresh();
    }
  }

  // Where this server links none, the page is as it was, unless some are already linked.
  if (!desktopLinking && desktops.length === 0) return null;

  return (
    <div className="card evidence-table">
      <div className="card-header">
        <h3>Desktops</h3>
      </div>
      <FetchNotice polled={listed} what="desktops" />
      {refusal && <Notice>{refusal}</Notice>}
      {!nothingLoaded(listed) && (
        <DataTable
          headers={["Node", "Owner", "Computer", "Trust", "Evidence", "History", ""]}
          hints={HINTS}
          count={desktops.length}
          empty="No desktops are linked yet"
          loading={listed.loading}
        >
          {desktops.map((desktop) => {
            const approved = desktop.trust_state === "graduated";
            const action = approved ? "Return to probation" : "Approve";
            const unplaced = !approved && !desktop.has_position;
            return (
              <tr key={desktop.node_id}>
                <td>
                  <div className="desktops-node">
                    <div className="mono">{desktop.node_id}</div>
                    {desktop.name}
                  </div>
                </td>
                <td>
                  <div className="desktops-owner">
                    <Owner owner={desktop.owner} />
                  </div>
                </td>
                <td className="desktops-computer">
                  <div>
                    {desktop.system} {desktop.app_version}
                  </div>
                  <div className="card-note">Linked {new Date(desktop.linked_at).toLocaleDateString()}</div>
                  <div className="card-note">
                    {desktop.last_seen_at ? `Last heard ${formatRelativeTime(desktop.last_seen_at)}` : "Never heard from"}
                  </div>
                </td>
                <td>
                  <span className={approved ? "badge online" : "badge warning"}>{TRUST_LABEL[desktop.trust_state]}</span>
                  <div className="card-note">
                    Epoch {desktop.epoch}
                    {desktop.epoch_started_at && `, since ${new Date(desktop.epoch_started_at).toLocaleDateString()}`}
                  </div>
                  {!desktop.has_position && <div className="card-note">No position yet</div>}
                </td>
                {approved && !desktop.evidence ? (
                  <td>{DASH}</td>
                ) : (
                  <td className="evidence-cell">
                    <ProbationEvidence evidence={desktop.evidence} />
                  </td>
                )}
                <td>
                  <div className="desktops-history">
                    <History events={desktop.events} />
                  </div>
                </td>
                <td data-label="">
                  {desktop.status === "retired" && <span className="badge private">Unlinked</span>}
                  {desktop.status === "blocked" && <span className="badge offline">Blocked</span>}
                  {desktop.status === "active" && (
                    <>
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        // Held until the reload lands, so no row offers a decision on what it showed before.
                        disabled={unplaced || deciding || listed.pending}
                        aria-label={`${action} ${desktop.node_id}`}
                        onClick={() => decide(desktop)}
                      >
                        {action}
                      </button>
                      {unplaced && <div className="card-note">Needs a position first</div>}
                    </>
                  )}
                </td>
              </tr>
            );
          })}
        </DataTable>
      )}
    </div>
  );
}
