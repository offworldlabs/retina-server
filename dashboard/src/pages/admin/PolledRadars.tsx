import { useState } from "react";
import { api } from "../../api/client";
import { DataTable, type ColumnHint } from "../../components/DataTable";
import { FetchNotice, Notice, nothingLoaded } from "../../components/Notice";
import { useFetch } from "../../hooks/usePolling";
import type { PolledRadar, PolledRadarListing, PolledRadarTrust } from "../../types";
import { ConnectRadar } from "./ConnectRadar";
import { ProbationEvidence } from "./ProbationEvidence";

// The last column is the buttons, which the card gives a line of their own.
const HINTS: (ColumnHint | undefined)[] = [
  "title", "primary", "primary", "primary", "secondary", "primary", "primary", "secondary", undefined,
];

const TRUST_LABEL: Record<PolledRadarTrust, string> = {
  probation: "On probation",
  graduated: "Graduated",
};

export const DECISION_LABEL: Record<string, string> = {
  registered: "Registered",
  graduated: "Graduated",
  returned_to_probation: "Returned to probation",
  removed: "Removed",
  retuned: "Retuned",
};

export function decidedBy(actor: string): string {
  if (actor.startsWith("admin:")) return actor.slice("admin:".length);
  if (actor === "poller") return "the radar";
  // Any other actor is the owner's account id.
  return "its owner";
}

function lastDecision(radar: PolledRadar): string {
  const event = radar.events[0];
  if (!event) return "—";
  const who = decidedBy(event.actor);
  const epoch = event.epoch === null ? "" : ` at epoch ${event.epoch}`;
  return `${DECISION_LABEL[event.kind] ?? event.kind} by ${who}${epoch}, ${new Date(event.at).toLocaleString()}`;
}

/** Polled stock-blah2 radars, the trust decision on each, and connecting one
 *  to an operator's address. A radar on probation never reaches the node list,
 *  which reads the public feed, so this is where an administrator finds one to
 *  graduate. */
export function PolledRadars() {
  const polled = useFetch<PolledRadarListing>(() => api.adminPolledRadars());
  const [refusal, setRefusal] = useState<string | null>(null);
  const [deciding, setDeciding] = useState(false);

  async function decide(radar: PolledRadar) {
    const next: PolledRadarTrust = radar.trust_state === "graduated" ? "probation" : "graduated";
    const question =
      next === "graduated"
        ? `Graduate ${radar.node_id} at epoch ${radar.epoch}? Its data will reach the solve, the archive and the public map.`
        : `Return ${radar.node_id} to probation? Its data will be held back from the solve, the archive and the public map.`;
    if (!window.confirm(question)) return;
    setRefusal(null);
    setDeciding(true);
    try {
      // The epoch on screen: the server refuses it once the radar has moved on.
      await api.setAdminPolledRadarTrust(radar.node_id, next, radar.epoch);
    } catch (e) {
      setRefusal((e as Error).message || "Could not apply the decision. Try again.");
    } finally {
      setDeciding(false);
      polled.refresh();
    }
  }

  async function takeBack(radar: PolledRadar) {
    const question =
      `Take back ${radar.node_id}? It stops being polled, and the account made for ` +
      `${radar.owner?.email ?? "its address"} goes too if it holds nothing else.`;
    if (!window.confirm(question)) return;
    setRefusal(null);
    setDeciding(true);
    try {
      await api.adminWithdrawPolledRadar(radar.node_id);
    } catch (e) {
      setRefusal((e as Error).message || "Could not take the connection back. Try again.");
    } finally {
      setDeciding(false);
      polled.refresh();
    }
  }

  const listing = polled.data;
  const radars = listing?.radars ?? [];
  return (
    <>
      <div className="card evidence-table">
        <div className="card-header">
          <h3>Polled radars</h3>
        </div>
        <FetchNotice polled={polled} what="polled radars" />
        {refusal && <Notice>{refusal}</Notice>}
        {listing && !listing.probation_enabled && (
          <p className="card-note">
            Probation is switched off, so every polled radar already reaches the solve, the archive and the public map.
            A decision here takes effect once it is back on.
          </p>
        )}
        {listing && !listing.polling_enabled && (
          <p className="card-note">This server does not poll radars, so none can be connected here.</p>
        )}
        {!nothingLoaded(polled) && (
          <DataTable
            headers={["Node ID", "Address", "Owner", "Liveness", "Epoch", "Trust", "Evidence", "Last decision", ""]}
            hints={HINTS}
            count={radars.length}
            empty="No polled radars are registered"
            loading={polled.loading}
          >
            {radars.map((radar) => {
              const action = radar.trust_state === "graduated" ? "Return to probation" : "Graduate";
              const waiting = radar.owner !== null && !radar.owner.signed_in;
              return (
                <tr key={radar.node_id}>
                  <td className="mono">{radar.node_id}</td>
                  <td className="mono">
                    <div className="radar-address">{radar.endpoint}</div>
                  </td>
                  <td>
                    {radar.owner?.email ?? "—"}
                    {waiting && (
                      <>
                        {" "}
                        <span className="badge info">Not signed in yet</span>
                      </>
                    )}
                  </td>
                  <td>{radar.liveness}</td>
                  <td className="mono">{radar.epoch}</td>
                  <td>
                    <span className={radar.trust_state === "graduated" ? "badge online" : "badge warning"}>
                      {TRUST_LABEL[radar.trust_state]}
                    </span>
                  </td>
                  {radar.trust_state === "graduated" && !radar.evidence ? (
                    <td>—</td>
                  ) : (
                    <td className="evidence-cell">
                      <ProbationEvidence evidence={radar.evidence ?? null} />
                    </td>
                  )}
                  <td>{lastDecision(radar)}</td>
                  <td data-label="">
                    <div className="btn-row">
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        // Held until the reload lands, so no row offers a decision on what it showed before.
                        disabled={deciding || polled.pending}
                        aria-label={`${action} ${radar.node_id}`}
                        onClick={() => decide(radar)}
                      >
                        {action}
                      </button>
                      {waiting && (
                        <button
                          type="button"
                          className="btn btn-danger btn-sm"
                          disabled={deciding || polled.pending}
                          aria-label={`Take back ${radar.node_id}`}
                          onClick={() => takeBack(radar)}
                        >
                          Take back
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </DataTable>
        )}
      </div>
      {listing?.polling_enabled && <ConnectRadar onConnected={polled.refresh} />}
    </>
  );
}
