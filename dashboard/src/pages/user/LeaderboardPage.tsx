import { Fragment, useMemo, useState } from "react";
import { api } from "../../api/client";
import { FetchNotice, nothingLoaded } from "../../components/Notice";
import { DataTable, useColumnSpan, type ColumnHint } from "../../components/DataTable";
import { Pager, clampPage } from "../../components/Pager";
import { StatCard } from "../../components/StatCard";
import { StatusBadge } from "../../components/StatusBadge";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { usePolling } from "../../hooks/usePolling";
import { useAuth } from "../../context/AuthContext";
import type { OwnedNode, RangeBound, RankStatus, SystemConstantBound } from "../../types";
import { DISCORD_URL, WEBSITE_URL } from "../../utils/community";
import { formatAvailability } from "../../utils/format";
import { shortRef } from "../../utils/nodes";
import { PHONE } from "../../styles/breakpoints";
import { rankWindows } from "../../utils/rankWindows";
import { formatRange, formatSystemConstant, rankStatusText } from "./contribution/figures";
import { DataLicenceNotice } from "./nodeDetail/PerformancePanel";
import "./leaderboard.css";

const PAGE_SIZE = 25;

/** How many nodes either side of each of theirs an owner is shown. */
const NEIGHBOURS = 2;

/** How often the owner's node list is asked for again. It changes on a claim,
 *  a release or a privacy choice, all made on other pages, and returning here
 *  from one of those asks afresh. */
const OWNED_EVERY_MS = 5 * 60_000;

/** One row as /api/radar/leaderboard sends it; the miss fields only to a
 *  caller with a session. A node the ranking leaves out has a null rank, and
 *  the fit's readings are null until a node has one. */
interface Entry {
  node_ref: string;
  name?: string | null;
  rank: number | null;
  rank_status?: RankStatus | null;
  detections: number;
  tracks: number;
  availability_7d: number | null;
  avg_snr: number;
  trust_score: number;
  online: boolean;
  system_constant_db?: number | null;
  system_constant_sigma_db?: number | null;
  system_constant_bound?: SystemConstantBound | null;
  range_50pct_km?: number | null;
  range_50pct_bound?: RangeBound | null;
  in_range?: number;
  missed?: number;
  miss_rate?: number;
}

/** Each ranking the page offers: the button that picks it, how the owner's
 *  standing names it, and the order it puts the rows in. */
const SORTS: Record<string, { label: string; noun: string; compare: (a: Entry, b: Entry) => number }> = {
  // The server's order: a stable sort that compares nothing leaves it as sent.
  rank: { label: "Rank", noun: "sensitivity", compare: () => 0 },
  // A node with no range yet goes last.
  range: {
    label: "Range",
    noun: "range",
    compare: (a, b) => (b.range_50pct_km ?? -1) - (a.range_50pct_km ?? -1),
  },
  detections: { label: "Detections", noun: "detections", compare: (a, b) => b.detections - a.detections },
  // A node not yet measured goes last.
  availability: {
    label: "Availability",
    noun: "availability",
    compare: (a, b) => (b.availability_7d ?? -1) - (a.availability_7d ?? -1),
  },
  trust: { label: "Trust", noun: "trust", compare: (a, b) => b.trust_score - a.trust_score },
  snr: { label: "SNR", noun: "SNR", compare: (a, b) => b.avg_snr - a.avg_snr },
  // Lowest first. Sent only to a caller with a session, so offered only to one.
  miss_rate: { label: "Miss Rate", noun: "miss rate", compare: (a, b) => (a.miss_rate || 0) - (b.miss_rate || 0) },
};

/** The column each ranking orders by, which a phone's card keeps in view. */
const SORT_COLUMNS: Record<string, string> = {
  rank: "Sensitivity",
  range: "50% Range",
  detections: "Detections",
  availability: "Availability",
  trust: "Trust",
  snr: "Avg SNR",
  miss_rate: "Miss Rate",
};

/** A row in the order the page is sorted by, the number it is shown with, null
 *  for a node with no rank, and whether the caller owns it. */
interface Ranked {
  entry: Entry;
  rank: number | null;
  mine: boolean;
}

/** The reason under an unranked node's name is a sentence, so it wraps in a
 *  measure of its own rather than setting the width of the column it sits in. */
const REASON_STYLE = { width: "30ch", whiteSpace: "normal" } as const;

/** What a node calls itself. The routes fall back to the whole ref when a node
 *  carries no name of its own, and a ref reads as its short form everywhere
 *  else in the console. */
function rowName(node: { name?: string | null; node_ref: string | null }): string {
  return node.name && node.name !== node.node_ref ? node.name : shortRef(node.node_ref) || "Unnamed node";
}

/** Why an owner's node has no place here. The leaderboard ranks only what
 *  /api/radar/analytics publishes, which never includes a node registered
 *  private. Probation is given as a fact rather than the cause: whether it
 *  holds a radar or a desktop back depends on a server switch the owner's list
 *  does not carry. */
function whyUnranked(node: OwnedNode): string {
  if (node.location_private) return "Its location is private, so it is not published";
  if (node.polled?.trust_state === "probation") return "Not ranked yet; the radar is still on probation";
  if (node.desktop?.trust_state === "probation") return "Not ranked yet; the node is still on probation";
  return "Not ranked yet";
}

function YoursTag() {
  return <span className="badge plain yours">Yours</span>;
}

/** One of the owner's nodes with no number to stand at: `why` takes the place
 *  of its readings. */
function UnrankedRow({ node, why, span }: { node: Entry | OwnedNode; why: string; span: number }) {
  return (
    <tr className="mine leaderboard-unranked">
      <td className="leaderboard-rank" data-label="">—</td>
      <td>
        <span className="rank-name">
          <span className="mono">{rowName(node)}</span>
          <YoursTag />
        </span>
      </td>
      <td colSpan={Math.max(1, span - 2)}>{why}</td>
    </tr>
  );
}

/** What each podium medal is called, for a reader who cannot see its metal. */
const PLACES = ["1st place", "2nd place", "3rd place"];

/** The medal on a podium tile, `place` counting from 0: the award glyph, in
 *  the metal its class gives it. */
function Medal({ place }: { place: number }) {
  return (
    <svg
      className={`podium-medal ${place === 0 ? "gold" : place === 1 ? "silver" : "bronze"}`}
      role="img"
      aria-label={PLACES[place]}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <circle cx="12" cy="8" r="7" />
      <polyline points="8.21 13.89 7 23 12 20 17 23 15.79 13.88" />
    </svg>
  );
}

/** What a podium tile leads with: a node's sensitivity once it has a fit, and
 *  its detections until then. */
function PodiumReading({ entry }: { entry: Entry }) {
  const fitted = entry.system_constant_db != null;
  return (
    <>
      <div style={{ fontSize: 20, fontWeight: 700 }}>
        {fitted
          ? formatSystemConstant(entry.system_constant_db, entry.system_constant_sigma_db, entry.system_constant_bound)
          : entry.detections.toLocaleString()}
      </div>
      <div className="card-note">{fitted ? "sensitivity" : "detections"}</div>
    </>
  );
}

function RankingRow({ ranked, showsMisses }: { ranked: Ranked; showsMisses: boolean }) {
  const { entry, rank, mine } = ranked;
  // The class is what takes the "#" a phone draws off the rank cell.
  const rowClass = [mine && "mine", rank === null && "leaderboard-unranked"].filter(Boolean).join(" ");
  return (
    <tr className={rowClass || undefined}>
      <td className="leaderboard-rank" data-label="" style={{ fontWeight: 600, color: "var(--text-primary)" }}>
        {rank}
      </td>
      <td>
        <span className="rank-name">
          <span className="mono">{rowName(entry)}</span>
          {mine && <YoursTag />}
        </span>
        {rank === null && (
          <div className="card-note" style={REASON_STYLE}>
            {rankStatusText(entry.rank_status)}
          </div>
        )}
      </td>
      <td>
        <StatusBadge online={entry.online} />
      </td>
      <td title="System constant: receiver, antenna and site folded into one figure, comparable between nodes. Higher is better">
        {formatSystemConstant(entry.system_constant_db, entry.system_constant_sigma_db, entry.system_constant_bound)}
      </td>
      <td
        title="How far out a narrowbody airliner at 5,000–20,000 ft is detected half the time"
        style={{ whiteSpace: "normal" }}
      >
        {formatRange(entry.range_50pct_km, entry.range_50pct_bound)}
      </td>
      <td>{entry.detections.toLocaleString()}</td>
      <td>{entry.tracks}</td>
      {showsMisses && (
        <>
          <td>{entry.in_range || 0}</td>
          <td style={{ color: (entry.missed || 0) > 0 ? "var(--warning)" : undefined }}>
            {entry.missed || 0}
          </td>
          <td style={{
            fontWeight: 600,
            color: (entry.miss_rate || 0) > 0.5 ? "var(--error)"
              : (entry.miss_rate || 0) > 0.2 ? "var(--warning)" : "var(--success)",
          }}>
            {(entry.in_range || 0) > 0 ? ((entry.miss_rate || 0) * 100).toFixed(1) + "%" : "—"}
          </td>
        </>
      )}
      <td title="Share of the last 7 days' minutes it delivered in">
        {formatAvailability(entry.availability_7d)}
      </td>
      <td>{entry.avg_snr.toFixed(1)} dB</td>
      <td>{(entry.trust_score * 100).toFixed(0)}%</td>
    </tr>
  );
}

export default function LeaderboardPage() {
  const [sortBy, setSortBy] = useState("rank");
  const [page, setPage] = useState(0);
  const [search, setSearch] = useState("");
  // The server sends the miss-detection fields only to a caller with a
  // session, so the columns over them exist only for one. Rendering them
  // regardless would report every node as having missed nothing.
  const { user } = useAuth();
  const showsMisses = Boolean(user);
  const isPhone = useMediaQuery(PHONE);
  const polled = usePolling(() => api.leaderboard(), 30000);
  // Polled apart from the rankings, so a failed ask keeps the last list rather
  // than taking the owner's standing off the page. A caller with no session
  // owns nothing, and asking would only be a 401. No earlier session's list
  // can show: the page remounts when the identity changes (DashboardLayout).
  const owned = usePolling(async () => (user ? ((await api.myNodes()) as OwnedNode[]) : []), OWNED_EVERY_MS);
  const { data, loading } = polled;
  const entries: Entry[] = data?.leaderboard || [];
  // Until a node has a fit the server still orders by detections, so the
  // default ranking goes by their name and keeps their column in view.
  const fitted = entries.some((e) => e.system_constant_db != null);
  const basis = sortBy === "rank" && !fitted ? "detections" : sortBy;

  // One list, so a header and its hint cannot drift apart. The sorted column
  // stays a labelled line on a phone's card, and the other readings go behind
  // More.
  const { headers, hints } = useMemo(() => {
    const metric = (header: string): [string, ColumnHint | undefined] => [
      header,
      SORT_COLUMNS[basis] === header ? undefined : "secondary",
    ];
    const columns: [string, ColumnHint | undefined][] = [
      ["#", undefined],
      ["Node", "title"],
      ["Status", "secondary"],
      metric("Sensitivity"),
      metric("50% Range"),
      metric("Detections"),
      metric("Tracks"),
      ...(showsMisses ? [metric("In Range"), metric("Missed"), metric("Miss Rate")] : []),
      metric("Availability"),
      metric("Avg SNR"),
      metric("Trust"),
    ];
    return { headers: columns.map(([h]) => h), hints: columns.map(([, hint]) => hint) };
  }, [basis, showsMisses]);
  const span = useColumnSpan(headers.length, hints);

  if (loading) return <div className="empty-state">Loading…</div>;

  const myNodes = Array.isArray(owned.data) ? owned.data : [];

  const { compare } = SORTS[sortBy];
  // Both lists are keyed on node_ref: the owner's also carries node_id, which
  // no public row does.
  const myRefs = new Set(myNodes.map((n) => n.node_ref).filter(Boolean));
  // Two groups whatever the sort, so a node with no rank never takes a place
  // among the ranked. The server's rank is its own number; any other sort
  // counts places within the ranked group.
  const ranked: Ranked[] = entries
    .filter((entry) => entry.rank !== null)
    .sort(compare)
    .map((entry, i) => ({
      entry,
      rank: sortBy === "rank" ? entry.rank : i + 1,
      mine: myRefs.has(entry.node_ref),
    }));
  const unranked: Ranked[] = entries
    .filter((entry) => entry.rank === null)
    .sort(compare)
    .map((entry) => ({ entry, rank: null, mine: myRefs.has(entry.node_ref) }));
  const standing = rankWindows(
    ranked.length,
    ranked.flatMap((r, i) => (r.mine ? [i] : [])),
    NEIGHBOURS,
  );
  const onBoard = new Set(entries.map((e) => e.node_ref));
  const offBoard = myNodes.filter((n) => !n.node_ref || !onBoard.has(n.node_ref));
  const myUnranked = unranked.filter((r) => r.mine);

  const top3 = ranked.slice(0, 3);
  const sortChoices = Object.keys(SORTS).filter((key) => showsMisses || key !== "miss_rate");
  const phoneSort = {
    options: sortChoices.map((key) => ({ value: key, label: SORTS[key].label })),
    value: sortBy,
    onChange: (v: string) => { setSortBy(v); setPage(0); },
  };

  const header = (
    <div className="page-header">
      <h1>Leaderboard & Community</h1>
      <p>Network-wide rankings and community links</p>
    </div>
  );
  if (nothingLoaded(polled)) {
    return (
      <>
        {header}
        <FetchNotice polled={polled} what="the leaderboard" />
      </>
    );
  }

  return (
    <>
      {header}
      <FetchNotice polled={polled} what="the leaderboard" />

      <div className="stats-grid">
        <StatCard label="Total Nodes" value={entries.length} tone="accent" />
        <StatCard label="Online Now" value={entries.filter((e) => e.online).length} tone="success" />
        <StatCard
          label="Total Detections"
          value={entries.reduce((s, e) => s + e.detections, 0).toLocaleString()}
          tone="warning"
        />
      </div>

      {/* Podium for top 3 */}
      {top3.length > 0 && (
        <div className="card">
          <div className="card-header"><h3>Top Performers</h3></div>
          <div className="card-body" style={{ display: "flex", gap: 16, justifyContent: "center", flexWrap: "wrap" }}>
            {top3.map(({ entry, mine }, i) => (
              <div key={entry.node_ref} style={{
                textAlign: "center",
                padding: "20px 24px",
                borderRadius: "var(--radius)",
                border: "1px solid var(--border)",
                background: i === 0 ? "var(--warning-light)" : "var(--bg-card-hover)",
                minWidth: 180,
              }}>
                <Medal place={i} />
                <div style={{ fontSize: 13, fontWeight: 600, color: "var(--text-primary)" }}>
                  #{i + 1}
                </div>
                <div className="mono" style={{ color: "var(--accent)", marginBottom: 4 }}>
                  {rowName(entry)}
                </div>
                <PodiumReading entry={entry} />
                {mine && <YoursTag />}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Sort control */}
      <div className="toolbar leaderboard-toolbar">
        {!isPhone && <span className="card-note">Sort by:</span>}
        {!isPhone && sortChoices.map((key) => (
          <button
            key={key}
            className={`btn ${sortBy === key ? "btn-primary" : "btn-secondary"} btn-sm`}
            onClick={() => { setSortBy(key); setPage(0); }}
          >
            {SORTS[key].label}
          </button>
        ))}
        <input
          type="text"
          placeholder="Search…"
          aria-label="Search nodes"
          inputMode="search"
          enterKeyHint="search"
          autoCapitalize="none"
          autoCorrect="off"
          spellCheck={false}
          value={search}
          onChange={(e) => { setSearch(e.target.value); setPage(0); }}
          className="input input-sm"
          style={{ marginLeft: "auto" }}
        />
      </div>

      {myNodes.length > 0 && (
        <div className="card leaderboard-listing">
          <div className="card-header">
            <h3>Your nodes</h3>
            <span className="card-note">
              {ranked.length === 0
                ? "No nodes ranked yet"
                : `Ranked by ${SORTS[basis].noun} among ${ranked.length} nodes, with ${NEIGHBOURS} either side`}
            </span>
          </div>
          <DataTable
            headers={headers}
            hints={hints}
            sort={phoneSort}
            count={standing.flat().length + myUnranked.length + offBoard.length}
          >
            {standing.map((run, k) => {
              const skipped = k > 0 ? run[0] - standing[k - 1][standing[k - 1].length - 1] - 1 : 0;
              return (
                <Fragment key={run[0]}>
                  {k > 0 && (
                    <tr className="rank-gap">
                      <td colSpan={span} data-gap={`${skipped} more`}>
                        {skipped} more
                      </td>
                    </tr>
                  )}
                  {run.map((i) => (
                    <RankingRow key={ranked[i].entry.node_ref} ranked={ranked[i]} showsMisses={showsMisses} />
                  ))}
                </Fragment>
              );
            })}
            {myUnranked.map(({ entry }) => (
              <UnrankedRow key={entry.node_ref} node={entry} why={rankStatusText(entry.rank_status)} span={span} />
            ))}
            {offBoard.map((node) => (
              <UnrankedRow key={node.node_id} node={node} why={whyUnranked(node)} span={span} />
            ))}
          </DataTable>
        </div>
      )}

      <div className="card leaderboard-listing">
        <div className="card-header"><h3>Rankings</h3></div>
        {(() => {
          const listed = [...ranked, ...unranked];
          const filtered = search
            ? listed.filter(({ entry: e }) => ((e.name || e.node_ref || "")).toLowerCase().includes(search.toLowerCase()))
            : listed;
          const totalPages = Math.ceil(filtered.length / PAGE_SIZE);
          const current = clampPage(page, totalPages);
          const paged = filtered.slice(current * PAGE_SIZE, (current + 1) * PAGE_SIZE);
          return (
            <>
              <DataTable headers={headers} hints={hints} sort={phoneSort} count={paged.length} empty="No nodes found">
                {paged.map((r, i) => (
                  <Fragment key={r.entry.node_ref}>
                    {r.rank === null && (i === 0 || paged[i - 1].rank !== null) && (
                      <tr className="rank-gap">
                        <td colSpan={span} data-gap="Unranked">
                          Unranked
                        </td>
                      </tr>
                    )}
                    <RankingRow ranked={r} showsMisses={showsMisses} />
                  </Fragment>
                ))}
              </DataTable>
              <Pager page={current} totalPages={totalPages} onPage={setPage} note={`${filtered.length} nodes`} />
            </>
          );
        })()}
      </div>

      {/* Community Links */}
      <div className="card">
        <div className="card-header"><h3>Community</h3></div>
        <div className="card-body">
          <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
            <a
              href={DISCORD_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn-primary"
            >
              <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor">
                <path d="M20.317 4.37a19.791 19.791 0 00-4.885-1.515.074.074 0 00-.079.037c-.21.375-.444.864-.608 1.25a18.27 18.27 0 00-5.487 0 12.64 12.64 0 00-.617-1.25.077.077 0 00-.079-.037A19.736 19.736 0 003.677 4.37a.07.07 0 00-.032.027C.533 9.046-.32 13.58.099 18.057a.082.082 0 00.031.057 19.9 19.9 0 005.993 3.03.078.078 0 00.084-.028c.462-.63.874-1.295 1.226-1.994a.076.076 0 00-.041-.106 13.107 13.107 0 01-1.872-.892.077.077 0 01-.008-.128 10.2 10.2 0 00.372-.292.074.074 0 01.077-.01c3.928 1.793 8.18 1.793 12.062 0a.074.074 0 01.078.01c.12.098.246.198.373.292a.077.077 0 01-.006.127 12.299 12.299 0 01-1.873.892.077.077 0 00-.041.107c.36.698.772 1.362 1.225 1.993a.076.076 0 00.084.028 19.839 19.839 0 006.002-3.03.077.077 0 00.032-.054c.5-5.177-.838-9.674-3.549-13.66a.061.061 0 00-.031-.03z"/>
              </svg>
              Join Discord
            </a>
            <a
              href={WEBSITE_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn-secondary"
            >
              Website
            </a>
          </div>
        </div>
      </div>
      <DataLicenceNotice />
    </>
  );
}
