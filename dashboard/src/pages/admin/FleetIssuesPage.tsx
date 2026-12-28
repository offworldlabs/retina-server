import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { api } from "../../api/client";
import { Dialog } from "../../components/Dialog";
import { FetchNotice, Notice, nothingLoaded } from "../../components/Notice";
import { DASH } from "../../utils/format";
import { buildRows, type FleetDataSources } from "./fleetData/fleetData";
import { ImportFile } from "./fleetData/ImportFile";
import { useKeptPolling } from "./fleetData/kept";
import { loadFleetData } from "./fleetData/load";
import {
  SEVERITIES,
  filterIssues,
  graphLink,
  NEEDS_FOLLOWUP,
  sortIssues,
  type FleetIssue,
  type FleetIssues,
  type IssueCategory,
  type IssueEdit,
  type IssueRule,
  type SeverityLevel,
  type Sort,
  type SortKey,
  type StatusFilter,
} from "./fleetIssues/issues";
import "./fleetIssues/fleetIssues.css";

const POLL_MS = 300_000;

/** The first is what the list opens on. */
const STATUSES: { value: StatusFilter; label: string }[] = [
  { value: "Open", label: "Open" },
  { value: NEEDS_FOLLOWUP, label: "Needs Followup" },
  { value: "Closed", label: "Closed" },
  { value: "all", label: "Open and closed" },
];

/** What an issue's status may be set to. */
const SETTABLE = ["Open", NEEDS_FOLLOWUP, "Closed"] as const;


/** The columns in order. One with a `sort` can order the list. */
const COLUMNS: { label: string; sub?: string; sort?: SortKey }[] = [
  { label: "Occurred", sort: "occurred" },
  { label: "Owner", sub: "System Name", sort: "node" },
  { label: "Contact Email/Discord", sub: "Account" },
  { label: "Type", sort: "type" },
  { label: "Severity", sort: "severity" },
  { label: "Status", sort: "status" },
  { label: "Known", sort: "known" },
  { label: "Issue", sort: "issue" },
  { label: "Data" },
  { label: "Detail" },
  { label: "Follow Up" },
  { label: "Closed On", sort: "closed_on" },
  { label: "Last Seen", sort: "last_seen" },
  { label: "Recorded", sort: "created" },
];

interface Loaded {
  sources: FleetDataSources;
  /** Null when the issues could not be read. */
  issues: FleetIssue[] | null;
  /** What the issues were written under, for the page to show: the rules
   *  for particular systems, what each severity means, and how each kind of
   *  issue is rated. */
  rules: IssueRule[];
  levels: SeverityLevel[];
  categories: IssueCategory[];
  /** When this load was asked for (performance.now()): what was saved before
   *  then is in it. */
  askedAt: number;
}

async function load(): Promise<Loaded> {
  const askedAt = performance.now();
  const [sources, issues] = await Promise.allSettled([
    // Names, types and contacts are all this page shows of a node.
    loadFleetData({ lean: true }),
    api.adminFleetIssues() as Promise<FleetIssues>,
  ]);
  if (sources.status === "rejected") throw sources.reason;
  const recorded = issues.status === "fulfilled" ? issues.value?.issues : null;
  const read = issues.status === "fulfilled" ? issues.value : null;
  const list = <T,>(entries: T[] | undefined): T[] => (Array.isArray(entries) ? entries : []);
  return {
    sources: sources.value,
    issues: Array.isArray(recorded) ? recorded : null,
    rules: list(read?.rules),
    levels: list(read?.levels),
    categories: list(read?.categories),
    askedAt,
  };
}

/** How an issue is rated, coloured by the first severity it names: some are
 *  "Medium while online, Info while offline". */
function Rated({ severity }: { severity: string }) {
  const first = SEVERITIES.find((s) => severity.startsWith(s));
  return (
    <span className="fleet-issues-level" data-severity={first}>
      {severity}
    </span>
  );
}

/** A follow-up note: read until it is clicked, then a box that saves when it
 *  is left or on Ctrl+Enter, and gives up on Escape. */
function FollowUp({ issue, onSave }: { issue: FleetIssue; onSave: (text: string) => Promise<void> }) {
  const [draft, setDraft] = useState<string | null>(null);
  if (draft === null) {
    return (
      <button
        type="button"
        className="fleet-issues-note"
        aria-label={`Edit the follow-up on ${issue.issue}`}
        onClick={() => setDraft(issue.follow_up ?? "")}
      >
        {issue.follow_up ?? ""}
      </button>
    );
  }
  const done = async () => {
    const text = draft.trim();
    setDraft(null);
    if (text !== (issue.follow_up ?? "")) await onSave(text);
  };
  return (
    <textarea
      className="fleet-issues-edit"
      aria-label={`Follow-up on ${issue.issue}`}
      value={draft}
      maxLength={1000}
      rows={3}
      autoFocus
      onChange={(e) => setDraft(e.target.value)}
      onBlur={() => void done()}
      onKeyDown={(e) => {
        if (e.key === "Escape") setDraft(null);
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) void done();
      }}
    />
  );
}

/** The Fleet Issues page. What it is filtered to lives in the address, so a
 *  day of the uptime grid can link straight to its node and day:
 *  /fleet-issues?node=<id>&day=YYYY-MM-DD. */
export default function FleetIssuesPage() {
  // What was set here, laid over the list until a load asked for after the
  // save has come back: from then on the row is the server's again. A load
  // already on its way when the save landed may not have it, so it is kept.
  const [edits, setEdits] = useState<Record<string, { issue: FleetIssue; savedAt: number }>>({});
  const polled = useKeptPolling<Loaded>("fleet-issues", load, POLL_MS, "", (loaded) =>
    setEdits((now) => {
      const kept = Object.entries(now).filter(([, edit]) => edit.savedAt >= loaded.askedAt);
      return kept.length === Object.keys(now).length ? now : Object.fromEntries(kept);
    }),
  );
  // The issues with a save on its way, whose controls wait for it.
  const [saving, setSaving] = useState<ReadonlySet<string>>(new Set());
  const [params, setParams] = useSearchParams();
  const nodeId = params.get("node");
  const day = params.get("day");
  const status = (STATUSES.find((s) => s.value === params.get("status"))?.value ?? "Open") as StatusFilter;
  const severity = params.get("severity");

  const set = (name: string, value: string) =>
    setParams(
      (now) => {
        const next = new URLSearchParams(now);
        if (value) next.set(name, value);
        else next.delete(name);
        return next;
      },
      { replace: true },
    );

  const { data } = polled;
  const [failed, setFailed] = useState<string | null>(null);
  // What the last sync of a fleet check came to.
  const [imported, setImported] = useState<string | null>(null);
  // The worst first, until a header is clicked.
  const [sort, setSort] = useState<Sort | null>({ key: "severity", dir: "asc" });
  const [showRetired, setShowRetired] = useState(false);
  const [showRules, setShowRules] = useState(false);
  const categoriesTop = useRef<HTMLHeadingElement>(null);
  // A press outside the window closes it: outside its panel is the dialog
  // element itself, which covers the page behind.
  useEffect(() => {
    if (!showRules) return;
    const outside = (event: MouseEvent) => {
      if (event.target instanceof HTMLDialogElement) setShowRules(false);
    };
    document.addEventListener("mousedown", outside);
    return () => document.removeEventListener("mousedown", outside);
  }, [showRules]);

  const save = async (issue: FleetIssue, fields: IssueEdit) => {
    setFailed(null);
    setSaving((now) => new Set(now).add(issue.id));
    try {
      const saved = (await api.adminUpdateFleetIssue(issue.id, fields)) as { issue: FleetIssue };
      setEdits((now) => ({ ...now, [issue.id]: { issue: saved.issue, savedAt: performance.now() } }));
    } catch (error) {
      setFailed(error instanceof Error ? error.message : "Could not save the change.");
    } finally {
      setSaving((now) => {
        const next = new Set(now);
        next.delete(issue.id);
        return next;
      });
    }
  };
  const named = useMemo(
    () => new Map((data ? buildRows(data.sources, Date.now() / 1000) : []).map((r) => [r.nodeId, r])),
    [data],
  );
  const issues = useMemo(() => {
    // A retired node's issues are left out unless asked for, by the switch
    // or by picking the node itself.
    const current = (data?.issues ?? [])
      .map((issue) => edits[issue.id]?.issue ?? issue)
      .filter((issue) => showRetired || issue.node_id === nodeId || !named.get(issue.node_id)?.retired);
    const kept = filterIssues(current, { nodeId, day, status, severity: severity?.toLowerCase() ?? null });
    const of = (id: string) => {
      const node = named.get(id);
      return { label: node?.owner ?? node?.systemName ?? id, type: node?.type ?? null };
    };
    return sort ? sortIssues(kept, sort, of) : kept;
  }, [data, edits, named, nodeId, day, status, severity, sort, showRetired]);
  // A column's first click puts it in order, the next turns it round.
  const sortBy = (key: SortKey) =>
    setSort((now) => (now?.key === key ? { key, dir: now.dir === "asc" ? "desc" : "asc" } : { key, dir: "asc" }));
  // Every node there is an issue for or the fleet knows, by what it is called.
  const nodes = useMemo(() => {
    const ids = new Set<string>((data?.issues ?? []).map((i) => i.node_id));
    for (const id of named.keys()) if (id) ids.add(id);
    if (nodeId) ids.add(nodeId);
    const label = (id: string) => named.get(id)?.owner ?? named.get(id)?.systemName ?? id;
    return [...ids].map((id) => ({ id, label: label(id) })).sort((a, b) => a.label.localeCompare(b.label));
  }, [data, named, nodeId]);

  return (
    <>
      <h1 className="fleet-issues-sr">Fleet Issues</h1>
      <FetchNotice polled={polled} what="the fleet" />
      {data && !data.issues && <Notice onRetry={polled.refresh}>Could not load the fleet&rsquo;s issues.</Notice>}
      {failed && <Notice tone="error">{failed}</Notice>}
      {imported && <Notice>{imported}</Notice>}

      <div className="toolbar fleet-issues-toolbar">
        <select
          className="input"
          aria-label="Filter by node"
          value={nodeId ?? ""}
          onChange={(e) => set("node", e.target.value)}
        >
          <option value="">All nodes</option>
          {nodes.map((n) => (
            <option key={n.id} value={n.id}>
              {n.label === n.id ? n.id : `${n.label} (${n.id})`}
            </option>
          ))}
        </select>
        <input
          className="input"
          type="date"
          aria-label="Filter by day"
          value={day ?? ""}
          onChange={(e) => set("day", e.target.value)}
        />
        <select
          className="input"
          aria-label="Filter by status"
          value={status}
          onChange={(e) => set("status", e.target.value === "Open" ? "" : e.target.value)}
        >
          {STATUSES.map((s) => (
            <option key={s.value} value={s.value}>
              {s.label}
            </option>
          ))}
        </select>
        <select
          className="input"
          aria-label="Filter by severity"
          value={severity ?? ""}
          onChange={(e) => set("severity", e.target.value)}
        >
          <option value="">All severities</option>
          {SEVERITIES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        {(nodeId || day || severity || status !== "Open") && (
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => setParams({}, { replace: true })}>
            Clear
          </button>
        )}
        <button
          type="button"
          className={showRetired ? "fleet-issues-check on" : "fleet-issues-check"}
          aria-pressed={showRetired}
          onClick={() => setShowRetired(!showRetired)}
        >
          Retired nodes
        </button>
        <span className="fleet-issues-right">
          {data?.issues && (
            <span className="fleet-issues-total" aria-label={`${issues.length.toLocaleString()} issues`}>
              <strong>{issues.length.toLocaleString()}</strong>
              issues
            </span>
          )}
          <ImportFile
            label="Sync fleet check"
            className="fleet-issues-check"
            send={async (document) => {
              const { opened, kept, closed, mender } = await api.adminSyncFleetCheck(document);
              const devices = mender === undefined ? "" : ` Mender details stored for ${mender} devices.`;
              return `Fleet check synced: ${opened} opened, ${kept} kept, ${closed} closed.${devices}`;
            }}
            onDone={(outcome) => {
              setImported(outcome);
              setFailed(null);
              polled.refresh();
            }}
            onFailed={(reason) => {
              setImported(null);
              setFailed(reason);
            }}
          />
          <button type="button" className="fleet-issues-check" onClick={() => setShowRules(true)} disabled={!data}>
            Issue categories
          </button>
        </span>
      </div>

      <Dialog
        open={showRules && !!data}
        title="Issue categories"
        onClose={() => setShowRules(false)}
        cancelLabel="Close"
        initialFocus={categoriesTop}
      >
        {data && (
          <div className="fleet-issues-categories">
            {/* Focused on open, so the window starts at its top and not at Close. */}
            <h3 ref={categoriesTop} tabIndex={-1}>
              Severity levels
            </h3>
            {data.levels.length ? (
              <table>
                <tbody>
                  {data.levels.map((level) => (
                    <tr key={level.severity}>
                      <th scope="row">
                        <span className="fleet-issues-level" data-severity={level.severity}>
                          {level.severity}
                        </span>
                      </th>
                      <td>{level.meaning}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="card-note">No severity levels are recorded.</p>
            )}

            <h3>Special rules</h3>
            {data.rules.length ? (
              <table>
                <thead>
                  <tr>
                    <th scope="col">Applies to</th>
                    <th scope="col">Rule</th>
                  </tr>
                </thead>
                <tbody>
                  {data.rules.map((rule, i) => (
                    <tr key={i}>
                      <td className="fleet-issues-who">
                        {rule.scope}
                        {(rule.nodes ?? []).map((id) => {
                          const node = named.get(id);
                          const name = [node?.owner, node?.systemName].filter(Boolean).join(", ");
                          return (
                            <span key={id} className="fleet-issues-rule-node">
                              {name || id}
                              {name && <span className="fleet-issues-sub">{id}</span>}
                            </span>
                          );
                        })}
                      </td>
                      <td>{rule.rule}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="card-note">No special rules are recorded.</p>
            )}

            <h3>Issues and their severity</h3>
            {data.categories.length ? (
              <table>
                <thead>
                  <tr>
                    <th scope="col">Issue</th>
                    <th scope="col">Customer / Field Test</th>
                    <th scope="col">Lab</th>
                    <th scope="col">Triggered when</th>
                    <th scope="col">Why it matters</th>
                  </tr>
                </thead>
                <tbody>
                  {data.categories.map((category) => (
                    <tr key={category.issue}>
                      <td className="fleet-issues-who">{category.issue}</td>
                      <td>
                        <Rated severity={category.severity} />
                      </td>
                      <td>
                        <Rated severity={category.lab ?? category.severity} />
                      </td>
                      <td>{category.when ?? ""}</td>
                      <td>{category.why ?? ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="card-note">No issue categories are recorded.</p>
            )}
          </div>
        )}
      </Dialog>

      {!nothingLoaded(polled) && data?.issues && (
        <div className="card fleet-issues-card">
          <div className="table-wrapper">
            <table className="fleet-issues">
              <thead>
                <tr>
                  {COLUMNS.map((column) => (
                    <th
                      key={column.label}
                      scope="col"
                      aria-sort={
                        column.sort && sort?.key === column.sort
                          ? sort.dir === "asc"
                            ? "ascending"
                            : "descending"
                          : undefined
                      }
                    >
                      {column.sort ? (
                        <button type="button" className="fleet-issues-sort" onClick={() => sortBy(column.sort!)}>
                          {column.label}
                          {sort?.key === column.sort && (
                            <span aria-hidden="true">{sort.dir === "asc" ? " ▲" : " ▼"}</span>
                          )}
                        </button>
                      ) : (
                        column.label
                      )}
                      {column.sub && <span className="fleet-issues-sub">{column.sub}</span>}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {issues.map((issue) => {
                  const node = named.get(issue.node_id);
                  const graph = graphLink(issue);
                  return (
                    <tr key={issue.id}>
                      <td>{issue.occurred ?? DASH}</td>
                      <td title={issue.node_id} className="fleet-issues-owner">
                        <Link
                          className="fleet-issues-system"
                          to={`/fleet-data?q=${encodeURIComponent(issue.node_id)}`}
                          aria-label={`Fleet Data for ${node?.owner ?? node?.systemName ?? issue.node_id}`}
                        >
                          {node?.owner ?? node?.systemName ?? issue.node_id}
                          <span className="fleet-issues-sub">
                            {node?.owner && node.systemName
                              ? node.systemName
                              : node?.owner || node?.systemName
                                ? issue.node_id
                                : ""}
                          </span>
                        </Link>
                      </td>
                      <td
                        className="fleet-issues-contact"
                        title={[node?.contact, node?.account].filter(Boolean).join("\n") || undefined}
                      >
                        {node?.contact ?? DASH}
                        {node?.account && <span className="fleet-issues-sub">{node.account}</span>}
                      </td>
                      <td>{node?.type ?? DASH}</td>
                      <td>
                        <select
                          className="input fleet-issues-severity"
                          data-severity={issue.severity}
                          aria-label={`Severity of ${issue.issue}`}
                          value={issue.severity ?? ""}
                          onChange={(e) => void save(issue, { severity: e.target.value })}
                          disabled={saving.has(issue.id)}
                        >
                          {!issue.severity && <option value="">{DASH}</option>}
                          {SEVERITIES.map((s) => (
                            <option key={s} value={s}>
                              {s}
                            </option>
                          ))}
                        </select>
                      </td>
                      <td>
                        <select
                          className="input fleet-issues-severity"
                          data-status={issue.status}
                          aria-label={`Status of ${issue.issue}`}
                          value={issue.status ?? ""}
                          onChange={(e) => void save(issue, { status: e.target.value })}
                          disabled={saving.has(issue.id)}
                        >
                          {!issue.status && <option value="">{DASH}</option>}
                          {SETTABLE.map((s) => (
                            <option key={s} value={s}>
                              {s}
                            </option>
                          ))}
                        </select>
                      </td>
                      <td>
                        <button
                          type="button"
                          className={issue.known ? "fleet-issues-known on" : "fleet-issues-known"}
                          aria-pressed={!!issue.known}
                          aria-label={`Known reason for ${issue.issue}`}
                          title="Understood and not ours to chase. The node's days under it show grey on the uptime grid."
                          onClick={() => void save(issue, { known: !issue.known })}
                          disabled={saving.has(issue.id)}
                        >
                          {issue.known ? "✓" : ""}
                        </button>
                      </td>
                      <td>{issue.issue}</td>
                      <td>
                        {graph ? (
                          <Link
                            className="btn btn-secondary btn-sm fleet-issues-graph"
                            to={graph}
                            aria-label={`Graph ${issue.issue} for ${issue.node_id}`}
                          >
                            Graph
                          </Link>
                        ) : (
                          DASH
                        )}
                      </td>
                      <td className="fleet-issues-text">{issue.detail ?? ""}</td>
                      <td className="fleet-issues-text">
                        <FollowUp issue={issue} onSave={(text) => save(issue, { follow_up: text })} />
                      </td>
                      <td>{issue.closed_on ?? DASH}</td>
                      <td>{issue.last_seen ?? DASH}</td>
                      <td>{issue.created ?? DASH}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {!issues.length && <p className="card-note">No issues match.</p>}
        </div>
      )}
    </>
  );
}
