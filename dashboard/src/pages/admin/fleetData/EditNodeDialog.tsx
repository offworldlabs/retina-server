import { useId, useState } from "react";

import { api } from "../../../api/client";
import { Dialog } from "../../../components/Dialog";
import { Notice } from "../../../components/Notice";
import { NOTE_FIELDS, RETIRED, type FleetDataRow, type NotesPatch } from "./fleetData";

interface Props {
  /** The node being edited. Its node_id is what the entry is kept under. */
  row: FleetDataRow & { nodeId: string };
  /** The types a node may be, as the server lists them. */
  types: readonly string[];
  onClose: () => void;
  /** The save landed; the page reads the fleet data again. */
  onSaved: () => void;
}

/** The form for what an operator keeps about one node: its name, who runs it,
 *  how to reach them, what kind of site it is. Saving writes the server's
 *  fleet data file and nothing else. Open while mounted. */
export function EditNodeDialog({
  row,
  types,
  onClose,
  onSaved,
}: Props) {
  // What the form opened with, to tell afterwards which fields were changed.
  const [opened] = useState<NotesPatch>(() => ({
    system_name: row.systemName ?? "",
    owner: row.owner ?? "",
    contact: row.contact ?? "",
    type: row.type ?? "",
    note: row.note ?? "",
    connection: row.connection ?? "",
    ram_gb: row.ramGb === null ? "" : String(row.ramGb),
    est_power_w: row.powerW === null ? "" : String(row.powerW),
    country: row.country ?? "",
    state: row.region ?? "",
    city: row.city ?? "",
  }));
  const [fields, setFields] = useState<NotesPatch>(opened);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = useId();
  const set = (name: keyof NotesPatch) => (value: string) =>
    setFields((was) => ({ ...was, [name]: value }));

  // Only the fields changed here are sent, so a field someone else set while
  // the form was open is not put back to what it was when the form opened.
  async function save() {
    if (busy) return;
    const changed = Object.fromEntries(
      NOTE_FIELDS.filter((name) => fields[name] !== opened[name]).map((name) => [name, fields[name]]),
    );
    if (Object.keys(changed).length === 0) {
      onClose();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.adminUpdateFleetData(row.nodeId, changed);
      onSaved();
    } catch (e) {
      setError(`Not saved: ${e instanceof Error ? e.message : String(e)}`);
      setBusy(false);
    }
  }

  // Retiring is a type like any other: the node and its data stay on the
  // server, and the pages leave it out unless asked. Nothing else typed into
  // the form is saved with it.
  async function retire() {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.adminUpdateFleetData(row.nodeId, { type: RETIRED });
      onSaved();
    } catch (e) {
      setError(`Not retired: ${e instanceof Error ? e.message : String(e)}`);
      setBusy(false);
    }
  }

  const textField = (
    name: keyof NotesPatch,
    label: string,
    maxLength: number,
  ) => (
    <div className="dialog-field">
      <label htmlFor={`${id}-${name}`}>{label}</label>
      <input
        id={`${id}-${name}`}
        type="text"
        className="input"
        value={fields[name]}
        maxLength={maxLength}
        onChange={(e) => set(name)(e.target.value)}
        readOnly={busy}
        autoComplete="off"
      />
    </div>
  );

  return (
    <Dialog
      open
      title="Edit node details"
      description={
        <>
          Kept by hand for <strong className="mono">{row.nodeId}</strong>. Leave
          a field empty to clear it.
        </>
      }
      busy={busy}
      onClose={onClose}
      onSubmit={save}
      actions={
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </button>
      }
    >
      {textField("system_name", "System name", 120)}
      {textField("owner", "Owner", 120)}
      {textField("contact", "Contact email / Discord", 200)}
      <div className="dialog-field">
        <label htmlFor={`${id}-type`}>Type</label>
        <select
          id={`${id}-type`}
          className="input"
          value={fields.type}
          onChange={(e) => set("type")(e.target.value)}
          disabled={busy}
        >
          <option value="">Not set</option>
          {types.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
      </div>
      {textField("note", "Note", 1000)}
      <div className="fleet-data-pairs">
        {textField("connection", "Connection (Wi-Fi / Ethernet)", 40)}
        {textField("ram_gb", "RAM (GB)", 12)}
        {textField("est_power_w", "Est. power (W)", 12)}
        {textField("country", "Country", 80)}
        {textField("state", "State", 80)}
        {textField("city", "City", 120)}
      </div>
      {error && <Notice tone="error">{error}</Notice>}

      <div className="fleet-data-danger">
        {row.type === RETIRED ? (
          <p>Retired. Give it another type above and save to bring it back.</p>
        ) : (
          <button type="button" className="btn btn-secondary btn-sm" onClick={retire} disabled={busy}>
            Retire node
          </button>
        )}
      </div>
    </Dialog>
  );
}
