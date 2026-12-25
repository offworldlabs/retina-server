import { useState, useEffect } from "react";
import { api } from "../../api/client";
import { DataTable } from "../../components/DataTable";
import { FetchNotice, nothingLoaded } from "../../components/Notice";
import { Pager, clampPage } from "../../components/Pager";
import { StatCard } from "../../components/StatCard";
import { UsageBar } from "../../components/UsageBar";
import { useNodeIds } from "../../hooks/useNodeIds";
import { useFetch } from "../../hooks/usePolling";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { PHONE } from "../../styles/breakpoints";
import { formatBytes } from "../../utils/format";
import { cutName } from "../../utils/nameCut";
import "./archiveNames.css";

const PAGE_SIZE = 50;

export default function StoragePage() {
  const phone = useMediaQuery(PHONE);
  const [page, setPage] = useState(0);
  const storageFetch = useFetch(() => api.adminStorage());
  const { data: storage, refresh: rescan } = storageFetch;
  // If the background scan hasn't completed yet, ask again in 10 s.
  useEffect(() => {
    if (storage?.status !== "initializing") return;
    const timer = setTimeout(rescan, 10000);
    return () => clearTimeout(timer);
  }, [storage, rescan]);
  // Keyed on the page, so turning it fetches again and shows the busy row
  // until the new page lands. Each answer carries the page it lists: a turn
  // that fails leaves the previous page's rows in the hook, and they are not
  // this page's to show.
  const archiveFetch = useFetch(
    () => api.archive(PAGE_SIZE, page * PAGE_SIZE).then((listing) => ({ page, listing })),
    page,
  );
  // The listing is the network archive's, which names each file by its node_ref;
  // the scan above is keyed on node_id, so a file's node is shown as that too.
  const nodeIds = useNodeIds();
  const { pending: loading } = archiveFetch;
  const archive = archiveFetch.data?.listing;
  const pageFetch = archiveFetch.data?.page === page ? archiveFetch : { ...archiveFetch, updatedAt: null };

  const archives = archive?.files || [];
  const total = archive?.total ?? archive?.count ?? 0;

  const totalPages = Math.ceil(total / PAGE_SIZE);
  const current = clampPage(page, totalPages);
  // The archive can shrink under the pager; a page past its end asks for the
  // last one instead, set during render so the stale page never paints.
  if (archive && !loading && current !== page) setPage(current);

  return (
    <>
      <div className="page-header">
        <h1>Data &amp; Storage</h1>
        <p>Storage usage and data management</p>
      </div>

      <FetchNotice polled={storageFetch} what="storage figures" />
      {storageFetch.loading ? (
        <div className="empty-state">Loading…</div>
      ) : (
        !nothingLoaded(storageFetch) && <StorageSummary storage={storage} />
      )}

      <FetchNotice polled={pageFetch} what="the archive listing" />
      {!nothingLoaded(archiveFetch) && (
        <div className="card">
          <div className="card-header"><h3>Recent Archives</h3></div>
          {/* Withheld when this page failed; the pager stays, so it can be left. */}
          {!nothingLoaded(pageFetch) && (
            <DataTable
              headers={["Filename", "Node", "Size", "Date"]}
              hints={["title", undefined, undefined, undefined]}
              count={archives.length}
              empty="No archives"
              loading={loading}
            >
              {archives.map((file, i) => {
                const key = typeof file === "string" ? file : (file.key || "");
                const parts = key.split("/");
                const name = parts[parts.length - 1] || key;
                // The segment before the filename, as the route and the Data Explorer read it.
                const segment = parts.length >= 4 ? parts[parts.length - 2] : "";
                const ref = segment.slice(segment.indexOf("=") + 1);
                const node = ref ? (nodeIds?.[ref] ?? ref) : "—";
                const size = file.size_bytes != null ? formatBytes(file.size_bytes) : "—";
                const date = file.modified ? new Date(file.modified).toLocaleString() : "—";
                const cut = phone ? cutName(name) : null;
                return (
                  <tr key={key || `row-${i}`}>
                    <td className="mono">
                      {cut ? (
                        <span className="archive-name" title={name}>
                          <span className="archive-name-head">{cut.head}</span>
                          <span className="archive-name-tail">{cut.tail}</span>
                        </span>
                      ) : (
                        name
                      )}
                    </td>
                    <td className="mono">{node}</td>
                    <td>{size}</td>
                    <td style={{ fontSize: 12 }}>{date}</td>
                  </tr>
                );
              })}
            </DataTable>
          )}
          <Pager page={current} totalPages={totalPages} onPage={setPage} note={`${total.toLocaleString()} archives`} />
        </div>
      )}
    </>
  );
}

/** What the storage scan reports: totals, disk, write rate and the per-node
 *  split. */
function StorageSummary({ storage }) {
  const perNode: [string, any][] = Object.entries(storage?.per_node ?? {});
  return (
    <>
      <div className="stats-grid">
        <StatCard
          label="Archive Files"
          value={storage?.archive_files?.toLocaleString() ?? "—"}
          tone="accent"
        />
        <StatCard
          label="Archive Size"
          value={storage?.archive_mb != null ? storage.archive_mb.toFixed(1) + " MB" : "—"}
        />
        <StatCard
          label="Disk Free"
          value={storage?.disk?.free_gb != null ? storage.disk.free_gb.toFixed(1) + " GB" : "—"}
          tone="success"
        />
        <StatCard
          label="Disk Used"
          value={storage?.disk?.used_pct != null ? storage.disk.used_pct.toFixed(1) + "%" : "—"}
          tone="warning"
        />
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-header"><h3>Disk Usage</h3></div>
          <div className="card-body">
            {storage?.disk ? (
              <>
                <UsageBar
                  label={<>{storage.disk.used_gb?.toFixed(1)} GB used of {storage.disk.total_gb?.toFixed(1)} GB</>}
                  value={<>{storage.disk.used_pct?.toFixed(1)}%</>}
                  pct={storage.disk.used_pct ?? null}
                />
                <table className="kv-table">
                  <tbody>
                    <tr>
                      <td>Total</td>
                      <td>{storage.disk.total_gb?.toFixed(2)} GB</td>
                    </tr>
                    <tr>
                      <td>Used</td>
                      <td>{storage.disk.used_gb?.toFixed(2)} GB</td>
                    </tr>
                    <tr>
                      <td>Free</td>
                      <td>{storage.disk.free_gb?.toFixed(2)} GB</td>
                    </tr>
                  </tbody>
                </table>
              </>
            ) : (
              <p className="muted">
                {storage?.status === "initializing" ? "Scan in progress…" : "No disk data"}
              </p>
            )}
          </div>
        </div>

        <div className="card">
          <div className="card-header"><h3>Write Rate</h3></div>
          <div className="card-body">
            {storage?.write_rate ? (
              <table className="kv-table">
                <tbody>
                  <tr>
                    <td>Total Write Rate</td>
                    <td>{storage.write_rate.total_mb_per_day?.toFixed(2)} MB/day</td>
                  </tr>
                  <tr>
                    <td>Est. Days Until Full</td>
                    <td style={{
                      fontWeight: 600,
                      color: (storage.write_rate.days_until_full || 0) < 30 ? "var(--error)"
                        : (storage.write_rate.days_until_full || 0) < 90 ? "var(--warning)" : "var(--success)",
                    }}>
                      {storage.write_rate.days_until_full > 0
                        ? storage.write_rate.days_until_full > 365
                          ? `${(storage.write_rate.days_until_full / 365).toFixed(1)} years`
                          : `${storage.write_rate.days_until_full} days`
                        : "—"}
                    </td>
                  </tr>
                </tbody>
              </table>
            ) : (
              <p className="muted">
                {storage?.status === "initializing" ? "Scan in progress…" : "No write rate data"}
              </p>
            )}
          </div>
        </div>
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-header"><h3>Local Storage</h3></div>
          <div className="card-body">
            <table className="kv-table">
              <tbody>
                <tr>
                  <td>Archive Files</td>
                  <td>{storage?.archive_files?.toLocaleString() ?? "—"}</td>
                </tr>
                <tr>
                  <td>Total Size</td>
                  <td>{storage?.archive_mb?.toFixed(2) ?? "0"} MB</td>
                </tr>
                <tr>
                  <td>Raw Bytes</td>
                  <td>{(storage?.archive_bytes || 0).toLocaleString()}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

      </div>

      {perNode.length > 0 && (
        <div className="card">
          <div className="card-header"><h3>Storage by Node</h3></div>
          <DataTable
            headers={["Node", "Files", "Size", "Write Rate"]}
            hints={["title", undefined, undefined, undefined]}
            count={perNode.length}
          >
            {perNode.map(([nodeId, info]) => {
              const rate = storage.write_rate?.per_node_bytes_per_day?.[nodeId] || 0;
              return (
                <tr key={nodeId}>
                  <td className="mono" style={{ color: "var(--accent)" }}>{nodeId}</td>
                  <td>{(info.files || 0).toLocaleString()}</td>
                  <td>{formatBytes(info.bytes || 0)}</td>
                  <td>{rate > 0 ? formatBytes(rate) + "/day" : "—"}</td>
                </tr>
              );
            })}
          </DataTable>
        </div>
      )}
    </>
  );
}
