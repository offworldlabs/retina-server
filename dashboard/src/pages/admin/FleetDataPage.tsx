import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";

import { FetchNotice, Notice, nothingLoaded } from "../../components/Notice";
import { RelativeTime } from "../../components/RelativeTime";
import { Link, useSearchParams } from "react-router-dom";

import { RetnodeLink } from "../../components/RetnodeLink";
import { SEVERITIES } from "./fleetIssues/issues";
import {
  DASH,
  fmt,
  formatAvailability,
  formatDuration,
} from "../../utils/format";
import { EditNodeDialog } from "./fleetData/EditNodeDialog";
import { useKeptPolling } from "./fleetData/kept";
import { loadFleetData } from "./fleetData/load";
import {
  type ExportDays, fleetFileName, fleetSheet } from "./fleetData/exportSheet";
import { workbook, XLSX_TYPE } from "./fleetData/xlsx";
import {
  RETIRED,
  buildRows,
  errorsText,
  menderTone,
  summarise,
  type FleetDataRow,
  type FleetDataSources,
  type ServerStatus,
  type ValueSource,
} from "./fleetData/fleetData";
import "./fleetData/fleetData.css";

const POLL_MS = 60_000;

/** Where a column's values come from. `mender` columns fill once the Mender
 *  snapshot reaches the server; `manual` ones are kept by hand, through the
 *  row's Edit; `pending` ones have nothing behind them yet. */
type Source = "server" | "mender" | "manual" | "pending";

type Group =
  | "System"
  | "Connectivity"
  | "Tracker"
  | "Issues"
  | "Software"
  | "Node Settings"
  | "Location";

/** The groups, in the order of the fleet check-in workbook's header row. */
const GROUPS: readonly Group[] = [
  "System",
  "Connectivity",
  "Issues",
  "Node Settings",
  "Tracker",
  "Software",
  "Location",
];

type SortValue = string | number | null;

interface Column {
  id: string;
  label: string;
  /** What its cells carry on their second line, named under the label. */
  sub?: string;
  group: Group;
  source: Source;
  /** The label where it names a unit, which the units switch changes. */
  labelFor?: (units: Units) => string;
  /** What the column sorts on; null sorts last either way. */
  value: (row: FleetDataRow) => SortValue;
  /** Whether the cell has nothing to show, where that is not simply the sort
   *  value being null: a cell that draws from more than one field. A blank
   *  cell waiting on Mender is drawn fainter. */
  blank?: (row: FleetDataRow) => boolean;
  render: (row: FleetDataRow, units: Units) => ReactNode;
  /** Numbers and dates sit centred, as in the workbook; text sits left. */
  align?: "left";
  /** What the "?" beside the name explains: the column, and what each thing
   *  it can say means. */
  help: { text: string; options?: readonly (readonly [string, string])[] };
}

const STATUS_TONE: Record<ServerStatus, string> = {
  Online: "online",
  Offline: "offline",
  Retired: "private",
  Blocked: "warning",
  "Not registered": "warning",
};

const count = (n: number | null): string =>
  n === null ? DASH : n.toLocaleString();
const date = (at: number | null): ReactNode =>
  at === null ? (
    DASH
  ) : (
    <time dateTime={new Date(at * 1000).toISOString()}>
      {new Date(at * 1000).toISOString().slice(0, 10)}
    </time>
  );
const pending = (): ReactNode => DASH;

/** The page's sources, the issues among them for the Issues columns. */
const loadWithIssues = () => loadFleetData({ issues: true, days: true, mender: true });

/** What each dot beside a value says of where the value came from. Orange is
 *  the colour of a Medium, which Mender's details going out of date is. */
const SOURCE_DOT: Record<ValueSource, string> = {
  mender: "From Mender.",
  node: "From the node itself.",
  "node-stale": "Mender's details for this node are out of date. This is from the node itself.",
  stale: "Mender's details for this node are out of date. This is the last Mender had.",
};
const DOT_HELP = [
  ["Green dot", "From Mender: its reading is the newer, or the node has not said."],
  ["Yellow dot", "From the node itself: its reading is the newer, or Mender has nothing for this node."],
  ["Orange dot", "Mender's details for the node are out of date. Hover the dot for where the value is from."],
] as const;

/** A value with the dot that says where it came from. Where the other source
 *  says something else, the hover text gives that too. */
const sourced = (value: ReactNode, source: ValueSource | null, otherSays: string | null = null): ReactNode =>
  value === null || source === null ? (
    (value ?? DASH)
  ) : (
    <span className="fleet-data-sourced">
      <span
        className="fleet-data-source-dot"
        data-from={source}
        title={
          otherSays === null
            ? SOURCE_DOT[source]
            : `${SOURCE_DOT[source]} ${source === "mender" || source === "stale" ? "The node says" : "Mender says"} ${otherSays}.`
        }
      />
      {value}
    </span>
  );

/** A span of seconds as a node's settings give it: 60 s, 10 min, 8 h. */
const every = (s: number): string =>
  s % 3600 === 0 ? `${s / 3600} h` : s % 60 === 0 && s >= 600 ? `${s / 60} min` : `${s} s`;

/** A severity as a chip, coloured as it is on the Fleet Issues page. */
const severityChip = (severity: string, text: string): ReactNode => (
  <span className="fleet-data-severity" data-severity={severity} title={severity}>
    {text}
  </span>
);

/** A node's open issues as a count for each severity it has any of, worst
 *  first, opening its open issues on the Fleet Issues page. */
function openIssues(r: FleetDataRow): ReactNode {
  if (!r.openIssues || !r.nodeId) return DASH;
  const counts = r.openIssues;
  const held = SEVERITIES.filter((s) => counts[s] > 0);
  if (!held.length) return "0";
  return (
    <Link
      className="fleet-data-issues"
      to={`/fleet-issues?node=${encodeURIComponent(r.nodeId)}`}
      aria-label={`Open issues for ${r.nodeId}: ${held.map((s) => `${counts[s]} ${s}`).join(", ")}`}
    >
      {held.map((s) => (
        <span key={s}>{severityChip(s, String(counts[s]))}</span>
      ))}
    </Link>
  );
}

/** The units the page speaks: miles and feet as the workbook does, or metric. */
type Units = "imperial" | "metric";

const UNITS_KEY = "fleet-data-units";
const SQ_KM_PER_SQ_MI = 2.589988;
const M_PER_FT = 0.3048;

/** The units last chosen in this browser, miles and feet until one is. */
function storedUnits(): Units {
  try {
    return window.localStorage.getItem(UNITS_KEY) === "metric" ? "metric" : "imperial";
  } catch {
    return "imperial";
  }
}

/** A whole number with its thousands marked, or a dash. */
const whole = (n: number | null): string => (n === null ? DASH : Math.round(n).toLocaleString());

/** What a node says it is doing, as a badge tone: the healthy state green,
 *  the ones on the way up or held amber, the ones that mean trouble red. */
const STATE_TONE: Record<string, string> = {
  streaming: "online",
  starting: "warning",
  paused: "warning",
  stalled: "offline",
  error: "offline",
  stopping: "private",
  external: "private",
};

/** The columns that stay put on the left, and stay on whatever group is
 *  switched off: a row without them is nobody's. */
const PINNED: ReadonlySet<string> = new Set(["node", "owner"]);

/** What a type reads as: a lab's nodes are told apart at a glance. */
const TYPE_TONE: Record<string, string> = {
  Lab: "private",
  Customer: "info",
  "Field Test": "online",
  "External": "private",
  Retired: "private",
  TBD: "warning",
};

const COLUMNS: readonly Column[] = [
  {
    id: "node",
    label: "Node ID",
    sub: "Server ID",
    group: "System",
    source: "server",
    align: "left",
    value: (r) => r.nodeId,
    render: (r) => (
      <div className="fleet-data-who">
        <span className="mono">
          {r.nodeId ? <RetnodeLink nodeId={r.nodeId} /> : DASH}
        </span>
        {r.nodeRef && <span className="mono fleet-data-sub">{r.nodeRef}</span>}
      </div>
    ),
    help: {
      text: "The node's own ID, linked to the node's own page. Under it, the server ID that public pages show in its place.",
    },
  },
  {
    id: "owner",
    label: "Owner",
    sub: "System Name",
    group: "System",
    source: "manual",
    align: "left",
    value: (r) => r.owner ?? r.systemName,
    render: (r) =>
      r.owner || r.systemName ? (
        <div
          className="fleet-data-who"
          title={[r.owner, r.systemName, r.note].filter(Boolean).join("\n")}
        >
          <span>{r.owner ?? DASH}</span>
          {r.systemName && (
            <span className="fleet-data-sub">{r.systemName}</span>
          )}
        </div>
      ) : (
        DASH
      ),
    help: {
      text: "Who runs the node, and under it the system's name. Hover a cell for the node's note.",
    },
  },
  {
    id: "contact",
    label: "Contact Email/Discord",
    sub: "Account",
    group: "System",
    source: "manual",
    align: "left",
    value: (r) => r.contact ?? r.account,
    render: (r) =>
      r.contact || r.account ? (
        <div
          className="fleet-data-who"
          title={[r.contact, r.account].filter(Boolean).join("\n")}
        >
          <span className="fleet-data-clip">{r.contact ?? DASH}</span>
          {r.account && (
            <span className="fleet-data-sub fleet-data-clip">{r.account}</span>
          )}
        </div>
      ) : (
        DASH
      ),
    help: {
      text: "How to reach the owner. Under it, the email of the account that claimed the node on the server, which the server fills in.",
    },
  },
  {
    id: "type",
    label: "Type",
    group: "System",
    source: "manual",
    value: (r) => r.type,
    render: (r) =>
      r.type ? (
        <span className={`badge ${TYPE_TONE[r.type] ?? "private"}`}>
          {r.type}
        </span>
      ) : (
        DASH
      ),
    help: {
      text: "What kind of site the node is.",
      options: [
        ["Customer", "An outside owner's system."],
        [
          "Field Test",
          "One of our own test systems, installed at a real site.",
        ],
        [
          "Lab",
          "A bench or development system. Expect it to be experimented on.",
        ],
        [
          "External",
          "A radar that is not one of our nodes, which the server collects data from. Treated like a test system.",
        ],
        ["TBD", "Not decided yet."],
        [
          "Retired",
          "Out of service. Left out of the counts and hidden on every page unless asked for. Nothing on the server is removed.",
        ],
      ],
    },
  },

  {
    id: "mender",
    label: "Mender Status",
    group: "Connectivity",
    source: "mender",
    value: (r) => r.menderStatus,
    render: (r) =>
      r.menderStatus ? (
        <span className="fleet-data-mender" data-tone={menderTone(r.menderStatus, r.retired) ?? undefined}>
          {r.menderStatus}
        </span>
      ) : (
        DASH
      ),
    help: {
      text: "Where the device stands in Mender, which delivers its software updates.",
      options: [
        ["accepted", "Approved. It can receive updates."],
        ["pending", "Asked to join and is waiting for approval."],
        ["preauthorized", "Approved ahead of its first connection."],
        ["rejected", "Turned away."],
        [
          "ambiguous",
          "More than one key is accepted for it, so the server will not trust it.",
        ],
        ["removed", "Taken out of Mender."],
      ],
    },
  },
  {
    id: "server",
    label: "Server Status",
    group: "Connectivity",
    source: "server",
    value: (r) => r.serverStatus,
    render: (r) => (
      <span className={`badge ${STATUS_TONE[r.serverStatus]}`}>
        {r.serverStatus}
      </span>
    ),
    help: {
      text: "Whether the node's data is reaching the radar server.",
      options: [
        ["Online", "Registered and sending heartbeats now."],
        ["Offline", "Registered, but not connected."],
        ["Retired", "Taken out of service on purpose."],
        ["Blocked", "The server is refusing its data."],
        [
          "Not registered",
          "Mender knows the device, but the server has never heard from it.",
        ],
      ],
    },
  },
  {
    id: "cloudflare",
    label: "Cloudflare Status",
    group: "Connectivity",
    source: "pending",
    value: () => null,
    render: pending,
    help: {
      text: "Whether the node's remote-access tunnel, its retnode.com page, is up. Separate from Server Status: a node can send data with its tunnel down.",
    },
  },
  {
    id: "state",
    label: "Node State",
    group: "Connectivity",
    source: "server",
    value: (r) => r.state,
    render: (r) => (r.state ? <span className={`badge ${STATE_TONE[r.state] ?? "private"}`}>{r.state}</span> : DASH),
    help: {
      text: "What the node last said it was doing. It is the node's own word, so it can be wrong, and an offline node keeps showing its last report.",
      options: [
        [
          "starting",
          "Its software is coming up and the radar is not running yet. Stuck here means setup was never finished or the radar never started.",
        ],
        [
          "streaming",
          "The radar is running and it is sending detections. The healthy state.",
        ],
        ["stalled", "The node is up but its radar has stopped producing."],
        [
          "paused",
          "It is holding off sending, usually because the server told it to wait.",
        ],
        ["error", "The node reports a fault."],
        ["stopping", "It is shutting down."],
        [
          "external",
          "Not one of our nodes, so it sends no report of its own. Server Status says whether its data is arriving.",
        ],
      ],
    },
  },
  {
    id: "first",
    label: "First Online (UTC)",
    group: "Connectivity",
    source: "server",
    value: (r) => r.firstOnline,
    render: (r) => date(r.firstOnline),
    help: { text: "The day the server first heard from the node." },
  },
  {
    id: "days",
    label: "Days Since First Online",
    group: "Connectivity",
    source: "server",
    value: (r) => r.daysSinceFirstOnline,
    render: (r) => count(r.daysSinceFirstOnline),
    help: { text: "Whole days since the server first heard from the node." },
  },
  {
    id: "seen",
    label: "Last Seen",
    group: "Connectivity",
    source: "server",
    value: (r) => r.lastSeen,
    render: (r) => <RelativeTime at={r.lastSeen} none="Never" />,
    help: {
      text: "How long ago the server last heard from the node. Hover a cell for the exact time.",
    },
  },
  {
    id: "a24",
    label: "% Online (24 h)",
    group: "Connectivity",
    source: "server",
    value: (r) => r.availability24h,
    render: (r) => formatAvailability(r.availability24h),
    help: {
      text: "The share of the last 24 hours the server was hearing from the node.",
    },
  },
  {
    id: "a7",
    label: "% Online (7 d)",
    group: "Connectivity",
    source: "server",
    value: (r) => r.availability7d,
    render: (r) => formatAvailability(r.availability7d),
    help: {
      text: "The share of the last 7 days the server was hearing from the node. Seven days is the longest the server keeps.",
    },
  },
  {
    id: "radio",
    label: "Radio data processed",
    group: "Connectivity",
    source: "server",
    value: (r) => r.radioShare24h,
    render: (r) => formatAvailability(r.radioShare24h),
    help: {
      text: "How much of what its radio received over the last 24 hours the node processed. Compare a node with itself: a slow one sits near 50% for good. Far below its usual, it is losing data. Blank for a polled radar, and with less than an hour measured.",
    },
  },
  {
    id: "uptime",
    label: "Up Since Boot",
    group: "Connectivity",
    source: "server",
    value: (r) => r.uptimeS,
    render: (r) =>
      r.uptimeS === null
        ? DASH
        : r.uptimeS >= 172_800
          ? `${Math.floor(r.uptimeS / 86_400)}d`
          : formatDuration(r.uptimeS),
    help: {
      text: "How long the node had been running since its last restart, as of its last report.",
    },
  },

  {
    id: "tracks",
    label: "Tracks (all time)",
    group: "Tracker",
    source: "server",
    value: (r) => r.tracks,
    render: (r) => count(r.tracks),
    help: {
      text: "Every track the server has built from this node since it first registered. A running total, not the workbook's 4-hour count.",
    },
  },
  {
    id: "detections",
    label: "Detections (all time)",
    group: "Tracker",
    source: "server",
    value: (r) => r.detections,
    render: (r) => count(r.detections),
    help: {
      text: "Every detection the node has sent since it first registered. A running total, not the workbook's 4-hour count.",
    },
  },
  {
    id: "area",
    label: "Coverage Seen (all time, mi²)",
    labelFor: (u) => `Coverage Seen (all time, ${u === "metric" ? "km²" : "mi²"})`,
    group: "Tracker",
    source: "server",
    value: (r) => r.areaSqMi,
    render: (r, u) => whole(r.areaSqMi === null ? null : u === "metric" ? r.areaSqMi * SQ_KM_PER_SQ_MI : r.areaSqMi),
    help: {
      text: "The area the server has seen this node detect aircraft over, since it first registered. Not the Tracker wedge area the workbook measures, which reads differently.",
    },
  },
  {
    id: "snr",
    label: "Avg SNR (dB)",
    group: "Tracker",
    source: "server",
    value: (r) => r.avgSnr,
    render: (r) => fmt(r.avgSnr, 1),
    help: {
      text: "The average strength of the node's detections over the noise. Higher is a cleaner signal.",
    },
  },
  {
    id: "rank",
    label: "Rank",
    group: "Tracker",
    source: "server",
    value: (r) => r.rank,
    render: (r) => count(r.rank),
    help: {
      text: "The node's place on the Performance page, 1 being best. Blank where there is not enough data to rank it.",
    },
  },

  {
    id: "errors",
    label: "Errors (24 h)",
    group: "Issues",
    source: "server",
    value: (r) => r.errors24h,
    render: (r) =>
      r.errors24h ? <Errors row={r} /> : count(r.errors24h),
    help: {
      text: "Errors the node reported about itself in the last 24 hours. Hover a count for the list, which can be saved as a text file. The server holds a node's last 64 errors: a count with a + is at least that many.",
    },
  },
  {
    id: "issues",
    label: "Open Issues",
    group: "Issues",
    source: "server",
    value: (r) => (r.openIssues ? SEVERITIES.reduce((sum, s) => sum + r.openIssues![s], 0) : null),
    render: openIssues,
    help: {
      text: "How many issues the node has open, a count for each severity. Click to open them on Fleet Issues.",
      options: [
        ["High", "Red."],
        ["Medium", "Orange."],
        ["Low", "Yellow."],
        ["Info", "Grey. Worth knowing, not a problem."],
      ],
    },
  },
  {
    id: "severity",
    label: "Highest Severity",
    group: "Issues",
    source: "server",
    // High sorts first ascending: the place the severity has in the scale.
    value: (r) => (r.worstSeverity ? SEVERITIES.indexOf(r.worstSeverity) : null),
    render: (r) => (r.worstSeverity ? severityChip(r.worstSeverity, r.worstSeverity) : r.openIssues ? "None" : DASH),
    help: { text: "The worst severity among the node's open issues." },
  },

  {
    id: "os",
    label: "OS Version",
    group: "Software",
    source: "mender",
    align: "left",
    value: (r) => r.osVersion,
    render: (r) => sourced(r.osVersion, r.osSource, r.osOtherSays),
    help: { text: "The OWL OS release installed on the node.", options: DOT_HELP },
  },
  {
    id: "retinaNode",
    label: "retina-node Version",
    group: "Software",
    source: "mender",
    align: "left",
    value: (r) => r.retinaNode,
    render: (r) => sourced(r.retinaNode, r.retinaNodeSource, r.retinaNodeOtherSays),
    help: {
      text: "The retina-node release installed on the node: its radar software, apart from the OS.",
      options: DOT_HELP,
    },
  },
  {
    id: "lastUpdate",
    label: "Last Update",
    sub: "Result, Date (UTC)",
    group: "Software",
    source: "mender",
    align: "left",
    value: (r) => r.lastUpdateAt,
    blank: (r) => r.lastUpdate === null && r.lastUpdateStatus === null && r.lastUpdateAt === null,
    render: (r) =>
      r.lastUpdate === null && r.lastUpdateStatus === null && r.lastUpdateAt === null ? (
        DASH
      ) : (
        <div className="fleet-data-who">
          {r.lastUpdate === null ? <span>{DASH}</span> : sourced(r.lastUpdate, r.lastUpdateSource)}
          <span className="fleet-data-sub" data-result={r.lastUpdateStatus ?? undefined}>
            {[r.lastUpdateStatus, r.lastUpdateAt === null ? null : new Date(r.lastUpdateAt * 1000).toISOString().slice(0, 10)]
              .filter(Boolean)
              .join(", ")}
          </span>
        </div>
      ),
    help: {
      text: "The last update Mender sent the node, how it ended and when. Sorts by the date.",
      // Only Mender knows a node's updates, so there is no yellow here.
      options: [DOT_HELP[0], DOT_HELP[2]],
    },
  },
  {
    id: "failedUpdates",
    label: "Failed Updates",
    group: "Software",
    source: "mender",
    value: (r) => r.failedUpdates,
    render: (r) =>
      r.failedUpdates === null ? (
        DASH
      ) : (
        <span
          title={
            r.lastFailure
              ? `${r.lastFailureAt === null ? "" : `${new Date(r.lastFailureAt * 1000).toISOString().slice(0, 10)} `}${r.lastFailure}`
              : undefined
          }
        >
          {count(r.failedUpdates)}
        </span>
      ),
    help: { text: "How many of the node's updates have failed. Hover a count for the last one that did." },
  },
  {
    id: "menderCheckin",
    label: "Mender Check-in (UTC)",
    group: "Software",
    source: "mender",
    value: (r) => r.menderCheckin,
    render: (r) => date(r.menderCheckin),
    help: { text: "When the node last asked Mender for an update." },
  },
  {
    id: "polls",
    label: "Mender Polling",
    sub: "Updates, Inventory",
    group: "Software",
    source: "mender",
    value: (r) => r.updatePollS,
    blank: (r) => r.updatePollS === null && r.inventoryPollS === null,
    render: (r) =>
      r.updatePollS === null && r.inventoryPollS === null ? (
        DASH
      ) : (
        <div className="fleet-data-who fleet-data-who--centred">
          <span>{r.updatePollS === null ? DASH : every(r.updatePollS)}</span>
          <span className="fleet-data-sub">{r.inventoryPollS === null ? DASH : every(r.inventoryPollS)}</span>
        </div>
      ),
    help: {
      text: "How often the node asks Mender for an update, and how often it sends its inventory. Sorts by the first.",
    },
  },
  {
    id: "osUpdated",
    label: "OS Updated (UTC)",
    group: "Software",
    source: "pending",
    value: (r) => r.osUpdated,
    render: (r) => date(r.osUpdated),
    help: { text: "When the node's OS was last changed." },
  },
  {
    id: "inventoryUpdated",
    label: "Inventory Updated (UTC)",
    group: "Software",
    source: "mender",
    value: (r) => r.inventoryUpdated,
    render: (r) => date(r.inventoryUpdated),
    help: {
      text: "When Mender last received the node's inventory: the details it reports about itself, such as versions and hardware.",
    },
  },
  {
    id: "device",
    label: "Device",
    group: "Software",
    source: "mender",
    align: "left",
    value: (r) => r.device,
    render: (r) => r.device ?? DASH,
    help: { text: "The software artifact Mender last saw installed on the node." },
  },
  {
    id: "deviceType",
    label: "Device Type",
    group: "Software",
    source: "mender",
    align: "left",
    value: (r) => r.deviceType,
    render: (r) => r.deviceType ?? DASH,
    help: { text: "The kind of device Mender has the node down as, such as the Pi 5 image it takes." },
  },
  {
    id: "blah2",
    label: "blah2 Version",
    group: "Software",
    source: "server",
    value: (r) => r.blah2,
    render: (r) => r.blah2 ?? DASH,
    help: {
      text: "The version of blah2, the radar processing software, the node is running.",
    },
  },
  {
    id: "tracker",
    label: "Tracker Version",
    group: "Software",
    source: "server",
    value: (r) => r.tracker,
    render: (r) => r.tracker ?? DASH,
    help: { text: "The version of the tracker software the node is running." },
  },
  {
    id: "config",
    label: "Config Version",
    group: "Software",
    source: "server",
    value: (r) => r.configVersion,
    render: (r) => count(r.configVersion),
    help: {
      text: "Which configuration the node is running. The number goes up each time its settings change.",
    },
  },

  {
    id: "mhz",
    label: "MHz",
    group: "Node Settings",
    source: "server",
    value: (r) => r.frequencyHz,
    render: (r) =>
      r.frequencyHz === null
        ? DASH
        : String(Math.round(r.frequencyHz / 1e5) / 10),
    help: { text: "The frequency the node is tuned to." },
  },
  {
    id: "station",
    label: "Station",
    group: "Node Settings",
    source: "server",
    value: (r) => r.station,
    render: (r) => r.station ?? DASH,
    help: {
      text: "The call sign of the transmitter the server matched to the node. Blank where it found no match.",
    },
  },
  {
    id: "cpu",
    label: "CPU %",
    group: "Node Settings",
    source: "server",
    value: (r) => r.cpuPct,
    render: (r) => fmt(r.cpuPct, 0),
    help: { text: "How busy the node's processor was at its last report." },
  },
  {
    id: "temp",
    label: "Temp (°F)",
    labelFor: (u) => `Temp (${u === "metric" ? "°C" : "°F"})`,
    group: "Node Settings",
    source: "server",
    value: (r) => r.tempC,
    render: (r, u) => whole(r.tempC === null ? null : u === "metric" ? r.tempC : (r.tempC * 9) / 5 + 32),
    help: { text: "The node's processor temperature at its last report." },
  },
  {
    id: "disk",
    label: "Disk Free (GB)",
    group: "Node Settings",
    source: "server",
    value: (r) => r.diskFreeMb,
    render: (r) => (r.diskFreeMb === null ? DASH : fmt(r.diskFreeMb / 1024, 1)),
    help: { text: "Free storage on the node at its last report." },
  },

  {
    id: "lat",
    label: "Latitude",
    group: "Location",
    source: "server",
    value: (r) => r.latitude,
    render: (r) => fmt(r.latitude, 4),
    help: { text: "The receiver's latitude, as the node is configured." },
  },
  {
    id: "lon",
    label: "Longitude",
    group: "Location",
    source: "server",
    value: (r) => r.longitude,
    render: (r) => fmt(r.longitude, 4),
    help: { text: "The receiver's longitude, as the node is configured." },
  },
  {
    id: "alt",
    label: "Altitude (ft)",
    labelFor: (u) => `Altitude (${u === "metric" ? "m" : "ft"})`,
    group: "Location",
    source: "server",
    value: (r) => r.altitudeFt,
    render: (r, u) => whole(r.altitudeFt === null ? null : u === "metric" ? r.altitudeFt * M_PER_FT : r.altitudeFt),
    help: { text: "The receiver's altitude, as the node is configured." },
  },
];

/** Set before a group's other columns. The last-24-hour tracker figures come
 *  first, then the daily averages, then the running totals. */
const BEFORE: readonly Column[] = [
  {
    id: "tracks24",
    label: "Tracks (24 h)",
    group: "Tracker",
    source: "pending",
    value: () => null,
    render: pending,
    help: {
      text: "Tracks the node produced in the last 24 hours. The server keeps the detections this needs, but nothing adds them up per node yet.",
    },
  },
  {
    id: "detections24",
    label: "Detections (24 h)",
    group: "Tracker",
    source: "pending",
    value: () => null,
    render: pending,
    help: { text: "Detections the node sent in the last 24 hours." },
  },
  {
    id: "coverage24",
    label: "Coverage (24 h, mi²)",
    labelFor: (u) => `Coverage (24 h, ${u === "metric" ? "km²" : "mi²"})`,
    group: "Tracker",
    source: "pending",
    value: () => null,
    render: pending,
    help: { text: "The area the node detected aircraft over in the last 24 hours." },
  },
  {
    id: "furthestTrack24",
    label: "Furthest Track (24 h, mi)",
    labelFor: (u) => `Furthest Track (24 h, ${u === "metric" ? "km" : "mi"})`,
    group: "Tracker",
    source: "pending",
    value: () => null,
    render: pending,
    help: {
      text: "How far the furthest track of the last 24 hours reached, worked out as the weekly check-in does: the average of the furthest detections on the track that reached furthest, leaving out detections near zero Doppler.",
    },
  },
  {
    id: "furthestDetection24",
    label: "Furthest Detection (24 h, mi)",
    labelFor: (u) => `Furthest Detection (24 h, ${u === "metric" ? "km" : "mi"})`,
    group: "Tracker",
    source: "pending",
    value: () => null,
    render: pending,
    help: { text: "The single furthest detection of the last 24 hours." },
  },
  {
    id: "tracksPerDay",
    label: "Tracks / Day (avg)",
    group: "Tracker",
    source: "server",
    value: (r) => r.tracksPerDay,
    render: (r) => whole(r.tracksPerDay),
    help: {
      text: "The node's all-time tracks divided by the days since it first came online. Days it spent offline count, so a node with long outages reads low.",
    },
  },
  {
    id: "detectionsPerDay",
    label: "Detections / Day (avg)",
    group: "Tracker",
    source: "server",
    value: (r) => r.detectionsPerDay,
    render: (r) => whole(r.detectionsPerDay),
    help: {
      text: "The node's all-time detections divided by the days since it first came online. Days it spent offline count, so a node with long outages reads low.",
    },
  },
];

/** Set after a group's other columns. */
const AFTER: readonly Column[] = [
  {
    id: "connection",
    label: "Connection",
    group: "Node Settings",
    source: "manual",
    value: (r) => r.connection,
    render: (r) => r.connection ?? DASH,
    help: { text: "How the node reaches the internet: Wi-Fi or Ethernet." },
  },
  {
    id: "ram",
    label: "RAM (GB)",
    group: "Node Settings",
    source: "manual",
    value: (r) => r.ramGb,
    render: (r) => (r.ramGb === null ? DASH : String(r.ramGb)),
    help: { text: "The memory on the node's board." },
  },
  {
    id: "power",
    label: "Est. Power (W)",
    group: "Node Settings",
    source: "manual",
    value: (r) => r.powerW,
    render: (r) => (r.powerW === null ? DASH : String(r.powerW)),
    help: { text: "An estimate of what the node draws. No node measures its own power yet." },
  },
  {
    id: "country",
    label: "Country",
    group: "Location",
    source: "manual",
    align: "left",
    value: (r) => r.country,
    render: (r) => r.country ?? DASH,
    help: { text: "The country the node is in." },
  },
  {
    id: "region",
    label: "State",
    group: "Location",
    source: "manual",
    align: "left",
    value: (r) => r.region,
    render: (r) => r.region ?? DASH,
    help: { text: "The state or province the node is in." },
  },
  {
    id: "city",
    label: "City",
    group: "Location",
    source: "manual",
    align: "left",
    value: (r) => r.city,
    render: (r) => (r.city ? <span className="fleet-data-clip" title={r.city}>{r.city}</span> : DASH),
    help: { text: "The city or area the node is in." },
  },
];

/** Every column, in the order of the groups and, within one, as set above. */
const ALL: readonly Column[] = GROUPS.flatMap((g) => [
  ...BEFORE.filter((c) => c.group === g),
  ...COLUMNS.filter((c) => c.group === g),
  ...AFTER.filter((c) => c.group === g),
]);

/** What a column's source adds to its explanation. */
const SOURCE_NOTE: Record<Exclude<Source, "server">, string> = {
  mender: "From Mender. Blank until Mender's details reach the server.",
  manual: "Kept by hand. Change it with the row's Edit.",
  pending: "Not built yet.",
};

/** The "?" beside a column's name, and the panel it opens: what the column
 *  is, and what each thing it can say means. Shown on hover and on focus, and
 *  drawn over the page rather than in the table, whose frame would clip it. */
function Help({ column, label }: { column: Pick<Column, "sub" | "help" | "source">; label: string }) {
  const button = useRef<HTMLButtonElement>(null);
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  const id = useId();
  const show = () => {
    const box = button.current?.getBoundingClientRect();
    if (!box) return;
    const left = Math.min(
      Math.max(8, box.left + box.width / 2 - HELP_WIDTH_PX / 2),
      window.innerWidth - HELP_WIDTH_PX - 8,
    );
    setAt({ left, top: box.bottom + 6 });
  };
  const hide = () => setAt(null);
  // A long panel under a header low on a short window is lifted to fit.
  const panel = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = panel.current;
    if (!el || !at) return;
    const over = el.getBoundingClientRect().bottom - (window.innerHeight - 8);
    if (over > 0) el.style.top = `${Math.max(8, at.top - over)}px`;
  }, [at]);
  const title = [label, column.sub].filter(Boolean).join(" / ");
  return (
    <>
      <button
        ref={button}
        type="button"
        className="fleet-data-help"
        aria-label={`About ${title}`}
        aria-describedby={at ? id : undefined}
        onMouseEnter={show}
        onMouseLeave={hide}
        onFocus={show}
        onBlur={hide}
        onKeyDown={(e) => e.key === "Escape" && hide()}
      >
        ?
      </button>
      {at &&
        createPortal(
          <div
            ref={panel}
            role="tooltip"
            id={id}
            className="fleet-data-pop"
            style={{ left: at.left, top: at.top, width: HELP_WIDTH_PX }}
          >
            <strong>{title}</strong>
            <p>{column.help.text}</p>
            {column.help.options && (
              <dl>
                {column.help.options.map(([term, meaning]) => (
                  <div key={term}>
                    <dt>{term}</dt>
                    <dd>{meaning}</dd>
                  </div>
                ))}
              </dl>
            )}
            {column.source !== "server" && (
              <p className="fleet-data-pop-source">
                {SOURCE_NOTE[column.source]}
              </p>
            )}
          </div>,
          document.body,
        )}
    </>
  );
}

const HELP_WIDTH_PX = 300;

function haystack(row: FleetDataRow): string {
  return [
    row.nodeId,
    row.nodeRef,
    row.systemName,
    row.owner,
    row.contact,
    row.type,
    row.account,
    row.osVersion,
    row.retinaNode,
    row.station,
    row.state,
    row.serverStatus,
  ]
    .filter(Boolean)
    .join("\n")
    .toLowerCase();
}

function compare(a: SortValue, b: SortValue, descending: boolean): number {
  if (a === null || b === null) return a === b ? 0 : a === null ? 1 : -1;
  const order =
    typeof a === "number" && typeof b === "number"
      ? a - b
      : String(a).localeCompare(String(b));
  return descending ? -order : order;
}

/** Hands the rows on screen, in their order, to the browser as an Excel
 *  file. Built here from what the page already holds: nothing is asked of the
 *  server. */
function download(rows: readonly FleetDataRow[], days: ExportDays) {
  const now = new Date();
  const url = URL.createObjectURL(
    new Blob([workbook(fleetSheet(rows, now, days))], { type: XLSX_TYPE }),
  );
  const link = document.createElement("a");
  link.href = url;
  link.download = fleetFileName(now, days);
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function saveErrors(row: FleetDataRow) {
  const now = new Date();
  const url = URL.createObjectURL(new Blob([errorsText(row, now)], { type: "text/plain;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  const stamp = now.toISOString().slice(0, 16).replace(/[-:]/g, "").replace("T", "_");
  link.download = `errors_${row.nodeId ?? "node"}_${stamp}.txt`;
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

const ERRORS_WIDTH_PX = 460;
/** How long the list stays once the pointer leaves, to reach it from the count. */
const ERRORS_LINGER_MS = 200;

/** A node's error count, opening the errors themselves: a list that scrolls,
 *  newest first, with a way to save it. It opens on the pointer or on focus,
 *  and stays while the pointer is on the count or on the list. */
function Errors({ row }: { row: FleetDataRow }) {
  const button = useRef<HTMLButtonElement>(null);
  const closing = useRef<number | null>(null);
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  const id = useId();
  const stay = () => {
    if (closing.current !== null) window.clearTimeout(closing.current);
    closing.current = null;
  };
  const show = () => {
    stay();
    const box = button.current?.getBoundingClientRect();
    if (!box) return;
    const left = Math.min(Math.max(8, box.left), window.innerWidth - ERRORS_WIDTH_PX - 8);
    // Under the count, or above it where there is no room under.
    const under = box.bottom + 4;
    setAt({ left, top: under + 260 > window.innerHeight ? Math.max(8, box.top - 264) : under });
  };
  const hide = () => {
    stay();
    closing.current = window.setTimeout(() => setAt(null), ERRORS_LINGER_MS);
  };
  useEffect(() => stay, []);
  return (
    <>
      <button
        ref={button}
        type="button"
        className="badge warning fleet-data-errors"
        aria-label={`${row.errors.length} errors on ${row.nodeId ?? "this node"} in the last 24 hours`}
        aria-expanded={!!at}
        aria-controls={at ? id : undefined}
        onMouseEnter={show}
        onMouseLeave={hide}
        onFocus={show}
        onClick={show}
        onKeyDown={(e) => e.key === "Escape" && setAt(null)}
      >
        {row.errors.length.toLocaleString()}
        {row.errorsFloor && "+"}
      </button>
      {at &&
        createPortal(
          <div
            id={id}
            role="dialog"
            aria-label={`Errors on ${row.nodeId ?? "this node"} in the last 24 hours`}
            className="fleet-data-pop fleet-data-errors-pop"
            style={{ left: at.left, top: at.top, width: ERRORS_WIDTH_PX }}
            onMouseEnter={stay}
            onMouseLeave={hide}
          >
            <div className="fleet-data-errors-head">
              <strong>
                {row.errors.length.toLocaleString()} errors, last 24 h
              </strong>
              <button type="button" className="btn btn-secondary btn-sm" onClick={() => saveErrors(row)}>
                Save .txt
              </button>
            </div>
            <ol className="fleet-data-errors-list">
              {[...row.errors].reverse().map((e, i) => (
                <li key={i}>
                  <time dateTime={e.at}>{e.at.slice(0, 19).replace("T", " ")} UTC</time>
                  {e.message}
                </li>
              ))}
            </ol>
          </div>,
          document.body,
        )}
    </>
  );
}

/** What the "?" on the summary explains: each count, and what it is out of. */
const SUMMARY_HELP: Pick<Column, "help" | "source"> = {
  source: "server",
  help: {
    text: "The fleet at a glance. Every count but the two totals is out of Devices.",
    options: [
      ["Devices", "Every system in service. Retired ones are left out."],
      ["Server total", "Every node on the radar server's list, retired ones included."],
      [
        "Mender total",
        "Every node on Mender's list. A dash until the server has a copy of that list.",
      ],
      ["Online", "Sending data to the server now."],
      ["Offline", "Known to the server but not sending."],
      ["Field / lab", "Systems that are not Lab or External, then Lab systems."],
      ["New this week", "First heard from in the last 7 days."],
      ["Errors (24 h)", "How many systems reported at least one error in the last 24 hours."],
    ],
  },
};

/** One count of the summary line: the header tiles of the other pages, kept
 *  to a line here so the table has the window. */
function Tally({
  label,
  value,
  tone,
}: {
  label: string;
  value: number | string;
  tone?: "success" | "warning" | "error";
}) {
  return (
    <div className="fleet-data-tally">
      <dd className={tone}>
        {typeof value === "number" ? value.toLocaleString() : value}
      </dd>
      <dt>{label}</dt>
    </div>
  );
}

/** Keeps the table's frame to what is left of the window under it, so its
 *  scroll bars are in reach without moving the page. Measured, because what
 *  sits above the table wraps differently at every width. */
function useFrameHeight(layout: string) {
  const frame = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState<number | null>(null);
  useLayoutEffect(() => {
    const measure = () => {
      const el = frame.current;
      if (!el) return;
      // What scrolls the page, and how far down its content may reach: the
      // window, or the console's own content pane less its bottom padding.
      let floor = window.innerHeight;
      let scrolled = window.scrollY;
      for (let node = el.parentElement; node; node = node.parentElement) {
        scrolled += node.scrollTop;
        const style = getComputedStyle(node);
        if (/auto|scroll/.test(style.overflowY)) {
          floor =
            node.getBoundingClientRect().bottom -
            (parseFloat(style.paddingBottom) || 0);
          break;
        }
      }
      // Where the frame starts with the page scrolled to its top, and what
      // its card draws under it.
      const box = el.getBoundingClientRect();
      const top = box.top + scrolled;
      const card = el.parentElement;
      const under = card
        ? card.getBoundingClientRect().bottom -
          box.bottom +
          (parseFloat(getComputedStyle(card).marginBottom) || 0)
        : 0;
      setHeight(
        Math.max(
          MIN_FRAME_PX,
          Math.floor(floor - top - under - FRAME_MARGIN_PX),
        ),
      );
    };
    measure();
    window.addEventListener("resize", measure);
    // The lines above the frame rewrap, and notices come and go, without the
    // window changing size.
    const watch =
      typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    const above = frame.current?.parentElement?.parentElement;
    if (watch && above) watch.observe(above);
    return () => {
      window.removeEventListener("resize", measure);
      watch?.disconnect();
    };
    // `layout` names what is drawn above the frame, so a line that appears
    // with the data is measured too.
  }, [layout]);
  return { frame, height };
}

/** The least the table's frame is given, however short the window. */
const MIN_FRAME_PX = 320;
/** Kept spare under the frame, so a rounding of half a pixel never brings
 *  the page's own scroll bar back. */
const FRAME_MARGIN_PX = 2;

interface Sort {
  id: string;
  descending: boolean;
}

export default function FleetDataPage() {
  const polled = useKeptPolling<FleetDataSources>("fleet-data", loadWithIssues, POLL_MS);
  // A link here can ask for one system: Fleet Issues' does, by the node's id.
  const [asked] = useSearchParams();
  const linked = (asked.get("q") ?? "").trim().toLowerCase();
  const [q, setQ] = useState(() => asked.get("q") ?? "");
  const [status, setStatus] = useState<ServerStatus | "all">("all");
  const [type, setType] = useState("all");
  const [showRetired, setShowRetired] = useState(false);
  const [exportDays, setExportDays] = useState<ExportDays>(1);
  const [units, setUnits] = useState<Units>(storedUnits);
  const chooseUnits = (next: Units) => {
    setUnits(next);
    try {
      window.localStorage.setItem(UNITS_KEY, next);
    } catch {
      // Not kept between visits, then; the switch still works.
    }
  };
  const [editing, setEditing] = useState<string | null>(null);
  const [hidden, setHidden] = useState<ReadonlySet<Group>>(new Set());
  const [sort, setSort] = useState<Sort>({ id: "node", descending: false });

  const { data, loading } = polled;
  const { frame, height } = useFrameHeight(
    `${nothingLoaded(polled)}/${Boolean(data)}/${data?.failed.length ?? 0}/${Boolean(polled.error)}`,
  );
  const all = useMemo(
    () => (data ? buildRows(data, Date.now() / 1000) : []),
    [data],
  );
  const totals = summarise(all);
  // How many nodes each list holds, retired ones among them. Mender's is not
  // known until the server has a snapshot of it.
  const counts = data?.fleet.counts;
  const serverTotal = counts ? counts.both + counts.registry_only : null;
  const menderTotal =
    counts && data?.fleet.mirror?.last_snapshot_at != null ? counts.both + counts.mender_only : null;

  const columns = ALL.filter(
    (c) => PINNED.has(c.id) || !hidden.has(c.group),
  );
  const groups = GROUPS.map((g) => ({
    group: g,
    span: columns.filter((c) => c.group === g).length,
  })).filter(({ span }) => span > 0);

  // The first column of each group, where the rule between two groups is
  // drawn. A pinned column is never one: it has an edge of its own.
  const starts = new Set(
    GROUPS.map(
      (g) => columns.find((c) => c.group === g && !PINNED.has(c.id))?.id,
    ).filter(Boolean) as string[],
  );
  const cellClass = (c: Column): string | undefined =>
    [
      c.align === "left" ? "fleet-data-left" : "",
      starts.has(c.id) ? "fleet-data-start" : "",
    ]
      .filter(Boolean)
      .join(" ") || undefined;

  const needle = q.trim().toLowerCase();
  const sortColumn = ALL.find((c) => c.id === sort.id) ?? ALL[0]!;
  const rows = all
    .filter(
      (r) =>
        // A retired node shows when asked for: by the switch, by its type,
        // or by a link to that one system, while the search is still its id.
        (showRetired ||
          type === RETIRED ||
          status === "Retired" ||
          !r.retired ||
          (!!linked && linked === needle && r.nodeId.toLowerCase() === linked)) &&
        (status === "all" || r.serverStatus === status) &&
        (type === "all" ||
          (type === "none" ? r.type === null : r.type === type)) &&
        (!needle || haystack(r).includes(needle)),
    )
    .sort((a, b) =>
      compare(sortColumn.value(a), sortColumn.value(b), sort.descending),
    );

  const types = data?.notes?.types ?? [];
  // Without the notes there is nothing to edit against: a save could only
  // be read back as a failure.
  const editable = Boolean(data?.notes);
  const edited =
    editing === null ? undefined : all.find((r) => r.nodeId === editing);

  const toggle = (group: Group) =>
    setHidden((was) => {
      const next = new Set(was);
      if (next.has(group)) next.delete(group);
      else next.add(group);
      return next;
    });

  return (
    <>
      <div className="fleet-data-top">
        <div className="fleet-data-lead">
          {/* The bar above already says where this is; the heading is kept
              for a screen reader and gives its line to the table. */}
          <h1 className="fleet-data-sr">Fleet Data</h1>
          <div className="toolbar fleet-data-toolbar">
            <input
              type="search"
              className="input"
              placeholder="Search nodes, names, owners, versions…"
              aria-label="Search the fleet data"
              value={q}
              onChange={(e) => setQ(e.target.value)}
            />
            <select
              className="input"
              aria-label="Filter by server status"
              value={status}
              onChange={(e) =>
                setStatus(e.target.value as ServerStatus | "all")
              }
            >
              <option value="all">All statuses</option>
              <option value="Online">Online</option>
              <option value="Offline">Offline</option>
              <option value="Retired">Retired</option>
              <option value="Blocked">Blocked</option>
            </select>
            <select
              className="input"
              aria-label="Filter by type"
              value={type}
              onChange={(e) => setType(e.target.value)}
            >
              <option value="all">All types</option>
              {types.map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
              <option value="none">No type set</option>
            </select>
            <span className="fleet-data-export">
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => download(rows, exportDays)}
                disabled={!data}
              >
                Download Excel
              </button>
              <select
                className="input fleet-data-span"
                aria-label="What the Excel file covers"
                value={exportDays}
                onChange={(e) => setExportDays(e.target.value === "7" ? 7 : 1)}
              >
                <option value="1">Today</option>
                <option value="7">Last 7 days</option>
              </select>
            </span>
            <div className="fleet-data-units" role="group" aria-label="Units">
              {(["imperial", "metric"] as const).map((u) => (
                <button
                  key={u}
                  type="button"
                  className={units === u ? "fleet-data-unit on" : "fleet-data-unit"}
                  aria-pressed={units === u}
                  onClick={() => chooseUnits(u)}
                >
                  {u === "imperial" ? "Imperial" : "Metric"}
                </button>
              ))}
            </div>
            <div className="fleet-data-break" />
            <div
              className="fleet-data-groups"
              role="group"
              aria-label="Column groups"
            >
              {GROUPS.map((g) => (
                <button
                  key={g}
                  type="button"
                  className={
                    hidden.has(g) ? "fleet-data-group" : "fleet-data-group on"
                  }
                  aria-pressed={!hidden.has(g)}
                  onClick={() => toggle(g)}
                >
                  {g}
                </button>
              ))}
            </div>
            <button
              type="button"
              className={showRetired ? "fleet-data-group on" : "fleet-data-group"}
              aria-pressed={showRetired}
              onClick={() => setShowRetired(!showRetired)}
            >
              Retired nodes
            </button>
            {data && (
              <span className="card-note">
                {rows.length.toLocaleString()} of{" "}
                {(showRetired ? all : all.filter((r) => !r.retired)).length.toLocaleString()}{" "}
                nodes
              </span>
            )}
          </div>
        </div>
        {!nothingLoaded(polled) && data && (
          <div className="fleet-data-aside">
            <span className="fleet-data-summary-help">
              <Help column={SUMMARY_HELP} label="Fleet summary" />
            </span>
            <dl className="card fleet-data-summary" aria-label="Fleet summary">
              <Tally label="Devices" value={totals.devices} />
              <Tally label="Server total" value={serverTotal ?? DASH} />
              <Tally label="Mender total" value={menderTotal ?? DASH} />
              <Tally label="Online" value={totals.online} tone="success" />
              <Tally
                label="Offline"
                value={totals.offline}
                tone={totals.offline ? "error" : undefined}
              />
              <Tally
                label="Field / lab"
                value={`${totals.field} / ${totals.lab}`}
              />
              <Tally label="New this week" value={totals.newThisWeek} />
              <Tally
                label="Errors (24 h)"
                value={totals.withErrors}
                tone={totals.withErrors ? "warning" : undefined}
              />
            </dl>
          </div>
        )}
      </div>
      <FetchNotice polled={polled} what="the fleet" />
      {data && data.failed.length > 0 && (
        <Notice onRetry={polled.refresh}>
          Could not load {data.failed.join(", ")}. Their columns are blank.
        </Notice>
      )}

      {!nothingLoaded(polled) && (
        <div className="card fleet-data-card">
          <div
            className="table-wrapper"
            ref={frame}
            style={height === null ? undefined : { maxHeight: height }}
          >
            <table>
              <thead>
                <tr className="fleet-data-group-row">
                  {groups.map(({ group, span }, i) => (
                    // The Edit column has no header of its own: it is under the
                    // first group, with the node it edits.
                    <th
                      key={group}
                      colSpan={i === 0 ? span + 1 : span}
                      scope="colgroup"
                    >
                      {group}
                    </th>
                  ))}
                </tr>
                <tr>
                  <th scope="col">
                    <span className="sr-only">Edit</span>
                  </th>
                  {columns.map((c) => {
                    const sorted = sort.id === c.id;
                    return (
                      <th
                        key={c.id}
                        scope="col"
                        className={cellClass(c)}
                        aria-sort={
                          sorted
                            ? sort.descending
                              ? "descending"
                              : "ascending"
                            : undefined
                        }
                      >
                        <div className="fleet-data-th">
                          <button
                            type="button"
                            className="fleet-data-sort"
                            onClick={() =>
                              setSort({
                                id: c.id,
                                descending: sorted ? !sort.descending : false,
                              })
                            }
                          >
                            <span>
                              {c.labelFor?.(units) ?? c.label}
                              {sorted && (
                                <span aria-hidden="true">
                                  {sort.descending ? " ▼" : " ▲"}
                                </span>
                              )}
                            </span>
                            {c.sub && (
                              <span className="fleet-data-th-sub">{c.sub}</span>
                            )}
                          </button>
                          <Help column={c} label={c.labelFor?.(units) ?? c.label} />
                        </div>
                      </th>
                    );
                  })}
                </tr>
              </thead>
              <tbody>
                {loading && (
                  <tr>
                    <td className="table-note" colSpan={columns.length + 1}>
                      Loading…
                    </td>
                  </tr>
                )}
                {!loading && rows.length === 0 && (
                  <tr>
                    <td className="table-note" colSpan={columns.length + 1}>
                      {needle || status !== "all"
                        ? "No nodes match"
                        : "No nodes in the registry yet"}
                    </td>
                  </tr>
                )}
                {!loading &&
                  rows.map((row) => (
                    <tr key={row.key}>
                      <td className="fleet-data-edit">
                        {row.nodeId && editable && (
                          <button
                            type="button"
                            className="btn btn-secondary btn-sm"
                            aria-label={`Edit ${row.systemName ?? row.nodeId}`}
                            onClick={() => setEditing(row.nodeId)}
                          >
                            Edit
                          </button>
                        )}
                      </td>
                      {columns.map((c) => (
                        <td
                          key={c.id}
                          className={cellClass(c)}
                          data-source={
                            (c.source === "mender" || c.source === "pending") &&
                            (c.blank ? c.blank(row) : c.value(row) === null)
                              ? c.source
                              : undefined
                          }
                        >
                          {c.render(row, units)}
                        </td>
                      ))}
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {edited?.nodeId && (
        <EditNodeDialog
          row={{ ...edited, nodeId: edited.nodeId }}
          types={types}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null);
            polled.refresh();
          }}
        />
      )}
    </>
  );
}
