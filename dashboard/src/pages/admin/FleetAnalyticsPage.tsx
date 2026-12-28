import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { api } from "../../api/client";
import { FetchNotice, Notice, nothingLoaded } from "../../components/Notice";
import { seriesColour, useChartTheme } from "../../utils/chartTheme";
import { DASH } from "../../utils/format";
import { RETIRED, buildRows, type FleetDataRow, type FleetDataSources } from "./fleetData/fleetData";
import { useKeptPolling } from "./fleetData/kept";
import { loadFleetData } from "./fleetData/load";
import {
  FIGURES,
  HISTORY_FIGURES,
  LIVE_FIGURES,
  broughtOnline,
  byBroughtOnline,
  nodeLabel,
  scatter,
  timeSeries,
  uptimeGrid,
  type DayState,
  type FleetHistory,
} from "./fleetAnalytics/history";
import { covers, dayState, type FleetIssue, type FleetIssues } from "./fleetIssues/issues";
import "./fleetAnalytics/fleetAnalytics.css";

const POLL_MS = 300_000;

type View = "uptime" | "explorer";

/** How many days of the grid to show; 0 is every day recorded. */
const WINDOWS = [
  { days: 30, label: "30 days" },
  { days: 90, label: "90 days" },
  { days: 0, label: "All" },
] as const;

const STATE_LABEL: Record<DayState, string> = {
  ok: "Online",
  issue: "Online, Medium or High issue open",
  low: "Online, Low issue open",
  medium: "Online, Medium issue open",
  high: "Online, High issue open",
  down: "Offline",
  expected: "Known reason",
  unknown: "No data",
};

/** What the X axis is when it is not another figure. */
const TIME = "time";

interface Loaded {
  sources: FleetDataSources;
  /** Null when the history could not be read; the live figures still draw. */
  history: FleetHistory | null;
  /** The fleet's issues, for the days a known one accounts for. Empty when
   *  they could not be read: the grid then shows the days as recorded. */
  issues: FleetIssue[];
}

/** The grid draws from who each node is and when it was heard from; the
 *  Explorer's live figures need the rest, asked for only once it is opened. */
async function load(lean: boolean): Promise<Loaded> {
  const [sources, history, issues] = await Promise.allSettled([
    loadFleetData({ lean }),
    api.adminFleetHistory() as Promise<FleetHistory>,
    api.adminFleetIssues() as Promise<FleetIssues>,
  ]);
  const found = issues.status === "fulfilled" ? issues.value?.issues : null;
  if (sources.status === "rejected") throw sources.reason;
  const recorded = history.status === "fulfilled" ? history.value : null;
  return {
    sources: sources.value,
    history: recorded && Array.isArray(recorded.days) && Array.isArray(recorded.releases) ? recorded : null,
    issues: Array.isArray(found) ? found : [],
  };
}

/** "Dec" over the first day of a month the grid shows, and nothing over the rest. */
const monthOf = (date: string, i: number, dates: readonly string[]): string =>
  i === 0 || date.slice(0, 7) !== dates[i - 1]!.slice(0, 7)
    ? new Date(`${date}T00:00:00Z`).toLocaleString("en", { month: "short", timeZone: "UTC" })
    : "";

/** A moment in epoch seconds as its UTC day, or a dash. */
const since = (at: number | null): string => (at === null ? DASH : new Date(at * 1000).toISOString().slice(0, 10));

/** What hovering a day says: its date, how the node stood, and the follow-up
 *  note where there is one. */
function dayTitle(
  date: string,
  state: DayState | null,
  inferred: boolean,
  note: unknown,
  retired: boolean,
  seen = false,
): string {
  let text = state ? STATE_LABEL[state] : retired ? "not in service (retired)" : "not in service";
  if (inferred) text += " (not heard from since before this day)";
  if (seen) text += " (not in the fleet check; the server heard from it this day)";
  if (state === "expected" && typeof note === "string" && note) text += `: ${note}`;
  return `${date}: ${text}`;
}

/** The release row as cells: each release from its day to the day before the
 *  next, and one blank cell over any days before the first. */
function releaseSpans(releases: readonly (string | null)[]): { label: string | null; start: number; span: number }[] {
  const spans: { label: string | null; start: number; span: number }[] = [];
  releases.forEach((label, i) => {
    const last = spans[spans.length - 1];
    if (label || !last) spans.push({ label, start: i, span: 1 });
    else last.span += 1;
  });
  return spans;
}

function Uptime({
  history,
  rows,
  window,
  issues,
}: {
  history: FleetHistory;
  rows: readonly FleetDataRow[];
  window: number;
  issues: readonly FleetIssue[];
}) {
  const grid = useMemo(
    () =>
      uptimeGrid(
        history,
        rows.map((r) => r.nodeId).filter((id): id is string => id !== null),
        window,
        new Map(
          rows.map(
            (r) =>
              [
                r.nodeId ?? "",
                {
                  lastSeen: r.lastSeen,
                  firstSeen: r.firstOnline,
                  online: broughtOnline(r, history),
                  retired: r.retired,
                },
              ] as const,
          ),
        ),
        (nodeId, date, recorded) => dayState(issues, nodeId, date, recorded),
      ),
    [history, rows, window, issues],
  );
  // What a day reads on hover as the reason it was expected: the note kept
  // with the day, else the follow-up on the known issue that accounts for it.
  const reason = (nodeId: string, date: string): unknown =>
    history.days.find((d) => d.date === date)?.nodes[nodeId]?.note ??
    issues.find((issue) => issue.known && issue.follow_up && issue.node_id === nodeId && covers(issue, date))
      ?.follow_up;
  const named = new Map(rows.map((r) => [r.nodeId, r]));
  const navigate = useNavigate();
  // A day opens the issues that were running on it for that node: why it
  // reads as it does.
  const openIssues = (nodeId: string, date: string) =>
    navigate(`/fleet-issues?node=${encodeURIComponent(nodeId)}&day=${date}&status=all`);
  // The grid opens on its newest days: today is at the far right.
  const scroller = useRef<HTMLDivElement>(null);
  const newest = grid.dates[grid.dates.length - 1];
  useEffect(() => {
    if (scroller.current) scroller.current.scrollLeft = scroller.current.scrollWidth;
  }, [newest, grid.dates.length]);
  if (!grid.dates.length) return <p className="card-note">No days recorded yet.</p>;
  return (
    <div className="card fleet-analytics-card">
      <div className="table-wrapper" ref={scroller}>
        <table className="fleet-uptime">
          <thead>
            <tr>
              <th scope="col" rowSpan={3} className="fleet-uptime-node">
                Owner
                <span className="fleet-uptime-sub">System Name</span>
              </th>
              <th scope="col" rowSpan={3} className="fleet-uptime-type">
                Type
              </th>
              <th scope="col" rowSpan={3} className="fleet-uptime-up">
                % Up
              </th>
              {grid.dates.map((date, i) => (
                <th
                  key={date}
                  className={monthOf(date, i, grid.dates) ? "fleet-uptime-month on" : "fleet-uptime-month"}
                >
                  <span>{monthOf(date, i, grid.dates)}</span>
                </th>
              ))}
            </tr>
            <tr>
              {releaseSpans(grid.releases).map(({ label, start, span }) => (
                <th
                  key={grid.dates[start]}
                  colSpan={span}
                  className={label ? "fleet-uptime-release on" : "fleet-uptime-release"}
                  title={label ? `${label} released ${grid.dates[start]}` : undefined}
                >
                  {label}
                </th>
              ))}
            </tr>
            <tr>
              {grid.dates.map((date) => (
                <th key={date} className="fleet-uptime-day" title={date}>
                  {Number(date.slice(8))}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {grid.rows.map((row) => {
              const node = named.get(row.nodeId);
              return (
                <tr key={row.nodeId}>
                  <th scope="row" className="fleet-uptime-node" title={row.nodeId}>
                    {node?.owner ?? node?.systemName ?? row.nodeId}
                    <span className="fleet-uptime-sub">
                      {node?.owner && node.systemName
                        ? node.systemName
                        : node?.owner || node?.systemName
                          ? row.nodeId
                          : ""}
                    </span>
                  </th>
                  <td
                    className="fleet-uptime-type"
                    title={`Online since ${since(node ? broughtOnline(node, history) : null)}`}
                  >
                    {node?.type ?? DASH}
                  </td>
                  <td className="fleet-uptime-up">{row.up === null ? DASH : `${row.up}%`}</td>
                  {row.cells.map((state, i) => (
                    <td
                      key={grid.dates[i]}
                      className={state ? `fleet-uptime-cell ${state}` : "fleet-uptime-cell"}
                      onClick={() => openIssues(row.nodeId, grid.dates[i]!)}
                      title={dayTitle(
                        grid.dates[i]!,
                        state,
                        row.inferred[i]!,
                        reason(row.nodeId, grid.dates[i]!),
                        !!node?.retired,
                        row.seen[i],
                      )}
                    />
                  ))}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="fleet-uptime-legend">
        <span className="fleet-uptime-hint">Click a day to see the issues that were open that day.</span>
        <span className="fleet-uptime-cell ok" /> Online
        <span className="fleet-uptime-cell low" /> Low issue
        <span className="fleet-uptime-cell medium" /> Medium issue
        <span className="fleet-uptime-cell high" /> High issue
        <span className="fleet-uptime-cell down" /> Offline
        <span className="fleet-uptime-cell expected" /> Known reason
        <span className="fleet-uptime-cell unknown" /> No data
        <span className="fleet-uptime-cell" /> Not in service
      </p>
    </div>
  );
}

function Explorer({ history, rows }: { history: FleetHistory | null; rows: readonly FleetDataRow[] }) {
  const chart = useChartTheme();
  // The address may name what to draw, as a link from an issue does:
  // ?view=explorer&y=<figure>&node=<id>.
  const [params] = useSearchParams();
  const asked = (name: string, known: (value: string) => boolean, otherwise: string) => {
    const value = params.get(name);
    return value && known(value) ? value : otherwise;
  };
  const isFigure = (key: string) => FIGURES.some((f) => f.key === key);
  const [x, setX] = useState(() => asked("x", isFigure, TIME));
  const [y, setY] = useState(() => asked("y", isFigure, HISTORY_FIGURES[0]!.key));
  const [node, setNode] = useState(() => asked("node", (id) => rows.some((r) => r.nodeId === id), "all"));
  const [average, setAverage] = useState(false);

  const overTime = x === TIME;
  const shown = node === "all" ? rows : rows.filter((r) => r.nodeId === node);
  const ids = shown.map((r) => r.nodeId).filter((id): id is string => id !== null);
  const label = new Map(rows.map((r) => [r.nodeId, nodeLabel(r)]));

  const xFigure = FIGURES.find((f) => f.key === x);
  const yFigure = FIGURES.find((f) => f.key === y) ?? FIGURES[0]!;
  const series = overTime && history ? timeSeries(history, yFigure.key, ids, average) : [];
  const points = !overTime && xFigure ? scatter(shown, xFigure, yFigure, history) : [];
  const drawn = average ? ["average"] : ids.filter((id) => series.some((p) => typeof p[id] === "number"));
  const yLabel = yFigure.label;

  /** Every figure, the Fleet Data page's first and the fleet check's after. */
  const figureOptions = (
    <>
      <optgroup label="Fleet Data">
        {LIVE_FIGURES.map((f) => (
          <option key={f.key} value={f.key}>
            {f.label}
          </option>
        ))}
      </optgroup>
      <optgroup label="Fleet check">
        {HISTORY_FIGURES.map((f) => (
          <option key={f.key} value={f.key}>
            {f.label}
          </option>
        ))}
      </optgroup>
    </>
  );

  return (
    <div className="card fleet-analytics-card">
      <div className="toolbar fleet-analytics-toolbar">
        <label>
          X axis
          <select className="input" aria-label="X axis" value={x} onChange={(e) => setX(e.target.value)}>
            <option value={TIME}>Time</option>
            {figureOptions}
          </select>
        </label>
        <label>
          Y axis
          <select className="input" aria-label="Y axis" value={y} onChange={(e) => setY(e.target.value)}>
            {figureOptions}
          </select>
        </label>
        <label>
          For
          <select className="input" aria-label="Node" value={node} onChange={(e) => setNode(e.target.value)}>
            <option value="all">Every node shown</option>
            {rows.map(
              (r) =>
                r.nodeId && (
                  <option key={r.nodeId} value={r.nodeId}>
                    {`${nodeLabel(r)} (${r.nodeId})`}
                  </option>
                ),
            )}
          </select>
        </label>
        {overTime && node === "all" && (
          <button
            type="button"
            className={average ? "fleet-analytics-check on" : "fleet-analytics-check"}
            aria-pressed={average}
            onClick={() => setAverage(!average)}
          >
            Fleet average
          </button>
        )}
      </div>

      {overTime && !history && <Notice>Could not load the history, so nothing can be drawn against time.</Notice>}
      {overTime && history && series.length === 0 && (
        <p className="card-note">
          {yFigure.value
            ? `${yLabel} is not recorded day by day yet, so there is nothing to draw against time. It can be drawn against another figure.`
            : `No recorded days hold ${yLabel} for these nodes.`}
        </p>
      )}
      {!overTime && points.length === 0 && <p className="card-note">No node has both figures.</p>}

      {overTime && series.length > 0 && (
        <div className="fleet-analytics-chart" role="img" aria-label={`${yLabel} over time`}>
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={series} margin={{ top: 8, right: 16, bottom: 4, left: 8 }}>
              <CartesianGrid strokeDasharray="3 3" stroke={chart.grid} />
              <XAxis dataKey="date" stroke={chart.axis} tick={{ fontSize: 11 }} minTickGap={24} />
              <YAxis stroke={chart.axis} tick={{ fontSize: 11 }} width={56} />
              {/* Listed highest first, the order the lines stand in above that day. */}
              <Tooltip
                contentStyle={chart.tooltip}
                cursor={chart.cursor}
                itemSorter={(item) => -(typeof item.value === "number" ? item.value : Number.NEGATIVE_INFINITY)}
              />
              {drawn.map((id, i) => (
                <Line
                  key={id}
                  type="linear"
                  dataKey={id}
                  name={id === "average" ? "Fleet average" : (label.get(id) ?? id)}
                  stroke={seriesColour(chart, i)}
                  strokeWidth={drawn.length > 8 ? 1.25 : 2}
                  dot={series.length < 40}
                  connectNulls
                  isAnimationActive={false}
                />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}

      {!overTime && points.length > 0 && xFigure && (
        <div className="fleet-analytics-chart" role="img" aria-label={`${yFigure.label} against ${xFigure.label}`}>
          <ResponsiveContainer width="100%" height="100%">
            <ScatterChart margin={{ top: 8, right: 16, bottom: 20, left: 8 }}>
              <CartesianGrid strokeDasharray="3 3" stroke={chart.grid} />
              <XAxis
                type="number"
                dataKey="x"
                name={xFigure.label}
                stroke={chart.axis}
                tick={{ fontSize: 11 }}
                domain={["auto", "auto"]}
                label={{ value: xFigure.label, position: "insideBottom", offset: -10, fill: chart.axis, fontSize: 12 }}
              />
              <YAxis
                type="number"
                dataKey="y"
                name={yFigure.label}
                stroke={chart.axis}
                tick={{ fontSize: 11 }}
                width={64}
                domain={["auto", "auto"]}
              />
              <Tooltip
                cursor={chart.cursor}
                content={({ payload }) => {
                  const point = payload?.[0]?.payload as
                    | { label: string; nodeId: string; x: number; y: number }
                    | undefined;
                  if (!point) return null;
                  return (
                    <div className="fleet-analytics-tip" style={chart.tooltip}>
                      <strong>{point.label}</strong> <span className="mono">{point.nodeId}</span>
                      <div>
                        {xFigure.label}: {Math.round(point.x * 10) / 10}
                      </div>
                      <div>
                        {yFigure.label}: {Math.round(point.y * 10) / 10}
                      </div>
                    </div>
                  );
                }}
              />
              <Scatter data={points} fill={seriesColour(chart, 0)} isAnimationActive={false} />
            </ScatterChart>
          </ResponsiveContainer>
        </div>
      )}

      <p className="card-note">
        {overTime
          ? `${yLabel}, a point for each day it was recorded. ${drawn.length} line${drawn.length === 1 ? "" : "s"}.`
          : `${points.length} node${points.length === 1 ? "" : "s"}, as the fleet stands now.`}
      </p>
    </div>
  );
}

/** When the newest day on record was last written, beside the Refresh button:
 *  "Updated 2026-12-14 16:01 UTC". */
function updated(history: FleetHistory | null): string | null {
  const at = history?.days[history.days.length - 1]?.recorded_at;
  const when = at ? new Date(at) : null;
  if (!when || Number.isNaN(when.getTime())) return null;
  return `Updated ${when.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

export default function FleetAnalyticsPage() {
  const [params] = useSearchParams();
  const [view, setView] = useState<View>(params.get("view") === "explorer" ? "explorer" : "uptime");
  // The Explorer's live figures are asked for from the first time it is
  // opened, and from then on: going back to the grid does not ask again.
  const [full, setFull] = useState(view === "explorer");
  const polled = useKeptPolling<Loaded>("fleet-visualization", () => load(!full), POLL_MS, full ? "full" : "lean");
  // Refresh: today's record is brought up to date on the server, which
  // otherwise does it every hour, and the page reads everything again.
  const [refreshing, setRefreshing] = useState(false);
  const [refreshFailed, setRefreshFailed] = useState<string | null>(null);
  const refresh = async () => {
    setRefreshing(true);
    setRefreshFailed(null);
    try {
      await api.adminRecordFleetHistory();
    } catch (error) {
      setRefreshFailed(`Today not updated: ${error instanceof Error ? error.message : String(error)}`);
    } finally {
      polled.refresh();
      setRefreshing(false);
    }
  };
  const [type, setType] = useState("all");
  const [window, setWindow] = useState<number>(90);
  const [retired, setRetired] = useState(false);

  const { data } = polled;
  const all = useMemo(() => (data ? buildRows(data.sources, Date.now() / 1000) : []), [data]);
  const types = data?.sources.notes?.types ?? [];
  const rows = useMemo(
    () =>
      all.filter(
        (r) =>
          r.nodeId &&
          (retired || type === RETIRED || !r.retired) &&
          (type === "all" || (type === "none" ? r.type === null : r.type === type)),
      ),
    [all, type, retired],
  );

  // The uptime grid's order: the node longest in service first.
  const inService = useMemo(() => byBroughtOnline(rows, data?.history ?? null), [rows, data]);

  return (
    <>
      <h1 className="fleet-analytics-sr">Fleet Visualization</h1>
      <FetchNotice polled={polled} what="the fleet" />
      {data && !data.history && <Notice onRetry={polled.refresh}>Could not load the fleet&rsquo;s history.</Notice>}

      <div className="toolbar fleet-analytics-toolbar">
        <div className="fleet-analytics-views" role="group" aria-label="View">
          {(["uptime", "explorer"] as const).map((v) => (
            <button
              key={v}
              type="button"
              className={view === v ? "fleet-analytics-view on" : "fleet-analytics-view"}
              aria-pressed={view === v}
              onClick={() => {
                setView(v);
                if (v === "explorer") setFull(true);
              }}
            >
              {v === "uptime" ? "Uptime" : "Explorer"}
            </button>
          ))}
        </div>
        <select className="input" aria-label="Filter by type" value={type} onChange={(e) => setType(e.target.value)}>
          <option value="all">All types</option>
          {types.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
          <option value="none">No type set</option>
        </select>
        {view === "uptime" && (
          <select
            className="input"
            aria-label="Days shown"
            value={window}
            onChange={(e) => setWindow(Number(e.target.value))}
          >
            {WINDOWS.map((w) => (
              <option key={w.days} value={w.days}>
                {w.label}
              </option>
            ))}
          </select>
        )}
        <button
          type="button"
          className={retired ? "fleet-analytics-check on" : "fleet-analytics-check"}
          aria-pressed={retired}
          onClick={() => setRetired(!retired)}
        >
          Retired nodes
        </button>
        {data && <span className="card-note">{rows.length.toLocaleString()} nodes</span>}
        <span className="card-note fleet-analytics-updated">{updated(data?.history ?? null)}</span>
        <button
          type="button"
          className="fleet-analytics-check"
          onClick={() => void refresh()}
          disabled={refreshing || !data}
        >
          {refreshing ? "Refreshing…" : "Refresh"}
        </button>
      </div>
      {refreshFailed && <Notice tone="error">{refreshFailed}</Notice>}

      {!nothingLoaded(polled) && data && view === "uptime" && data.history && (
        <Uptime history={data.history} rows={inService} window={window} issues={data.issues} />
      )}
      {!nothingLoaded(polled) && data && view === "explorer" && <Explorer history={data.history} rows={rows} />}
    </>
  );
}
