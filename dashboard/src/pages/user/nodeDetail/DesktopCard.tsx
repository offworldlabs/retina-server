import type { OwnedDesktop } from "../../../types";

/** The computer a desktop node runs on, and where its review stands. */
export function DesktopCard({ desktop }: { desktop: OwnedDesktop }) {
  const reviewed = desktop.trust_state === "graduated";
  return (
    <div className="card">
      <div className="card-header"><h3>This computer</h3></div>
      <div className="card-body card-stack">
        <table className="kv-table">
          <tbody>
            <tr>
              <td>System</td>
              <td>{desktop.system}</td>
            </tr>
            <tr>
              <td>App version</td>
              <td className="mono">{desktop.app_version ?? "—"}</td>
            </tr>
            <tr>
              <td>Linked</td>
              <td>{new Date(desktop.linked_at).toLocaleString()}</td>
            </tr>
            <tr>
              <td>Review</td>
              <td>
                <span className={reviewed ? "badge online" : "badge warning"}>
                  {reviewed ? "Reviewed" : "On probation"}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
        <p className="card-note">
          {reviewed
            ? "Moving the receiver, changing the transmitter or linking the computer again puts it back on probation."
            : "On probation it is on your nodes list and map, and stays out of the network\u2019s solves, the archive and the public map until an administrator has reviewed it."}
        </p>
      </div>
    </div>
  );
}
