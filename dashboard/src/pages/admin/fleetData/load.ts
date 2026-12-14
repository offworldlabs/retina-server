/**
 * The Fleet Data rows' sources, fetched together. Shared by the Fleet Data
 * page and Fleet Visualization, which reads the same nodes.
 */

import { api } from "../../../api/client";
import type { AdminFleet, AdminFleetPerformance } from "../../../types";
import type { FleetIssues } from "../fleetIssues/issues";
import type { FleetDataSources, FleetNotes, NodeAnalytics, NodeReportRow, RadarNode } from "./fleetData";

/** One request per source. The fleet read is the page; any other that fails
 *  leaves its columns blank and is named, not fatal.
 *
 *  `lean` asks only for the fleet's rows and the hand-kept details: who and
 *  what each node is, and when it was last heard from. For a page that names
 *  nodes without showing their figures, it leaves the node reports, the node
 *  list, the analytics and the performance unasked for and null. */
export async function loadFleetData({
  issues: withIssues = false,
  days: withDays = false,
  lean = false,
} = {}): Promise<FleetDataSources> {
  const skip = Promise.resolve(null);
  const [fleet, reports, nodes, analytics, performance, notes, issues, history] = await Promise.allSettled([
    api.adminFleet() as Promise<AdminFleet>,
    lean ? skip : (api.adminNodeReports() as Promise<NodeReportRow[]>),
    lean ? skip : (api.nodes() as Promise<{ nodes?: Record<string, RadarNode> }>),
    lean ? skip : (api.analytics() as Promise<{ nodes?: Record<string, NodeAnalytics> }>),
    lean ? skip : (api.adminFleetPerformance() as Promise<AdminFleetPerformance>),
    api.adminFleetData() as Promise<FleetNotes>,
    // Only where the page shows them: the pages that list issues read them themselves.
    withIssues ? (api.adminFleetIssues() as Promise<FleetIssues>) : skip,
    withDays ? (api.adminFleetHistory() as Promise<{ days?: FleetDataSources["days"] }>) : skip,
  ]);
  if (fleet.status === "rejected") throw fleet.reason;
  const failed: string[] = [];
  const ok = <T,>(result: PromiseSettledResult<T>, name: string): T | null => {
    if (result.status === "fulfilled") return result.value;
    failed.push(name);
    return null;
  };
  const reportRows = ok(reports, "heartbeat reports");
  const nodeList = ok(nodes, "the node list");
  const stats = ok(analytics, "analytics");
  const perf = ok(performance, "performance");
  const written = ok(notes, "the hand-kept details");
  const found = ok(issues, "the issues");
  const record = ok(history, "the daily record");
  return {
    fleet: fleet.value,
    reports: Array.isArray(reportRows) ? reportRows : null,
    nodes: nodeList?.nodes ?? null,
    analytics: stats?.nodes ?? null,
    performance: Array.isArray(perf?.nodes) ? perf.nodes : null,
    notes: written?.nodes
      ? {
          nodes: written.nodes,
          types: Array.isArray(written.types) ? written.types : [],
        }
      : null,
    issues: Array.isArray(found?.issues) ? found.issues : null,
    days: Array.isArray(record?.days) ? record.days : null,
    failed,
  };
}
