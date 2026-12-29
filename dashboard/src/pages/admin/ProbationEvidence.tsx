import type { ProbationEvidence as Evidence } from "../../types";
import { DASH, formatDuration } from "../../utils/format";
import "./probationEvidence.css";

/** The badge's tone and words for each verdict on the declared position. */
const VERDICT: Record<Evidence["position"]["verdict"], [string, string]> = {
  fits: ["online", "Position fits"],
  does_not_fit: ["offline", "Position doesn't fit"],
  unclear: ["info", "Position unclear"],
};

/** Keeps a value with its unit or its name where a line wraps. */
const NBSP = "\u00a0";

/** An error's average or RMS to one place, or a dash where nothing was matched. */
function reading(n: number, value: number | null, unit?: string): string {
  if (!n || value === null) return DASH;
  // Rounded before it is written, so that nothing reads "−0.0".
  const rounded = Math.round(value * 10) / 10 || 0;
  return `${rounded.toFixed(1).replace("-", "−")}${unit ? NBSP + unit : ""}`;
}

/** What a node on probation has shown, for whoever decides its trust: whether
 *  its position fits, how many of the aircraft it should have seen it matched,
 *  and how far off those matches were. */
export function ProbationEvidence({ evidence }: { evidence: Evidence | null }) {
  if (!evidence) return <div className="probation-evidence muted">Nothing measured yet</div>;
  const { position, aircraft, delay_us: delay, doppler_hz: doppler } = evidence;
  // A server newer than this page may send a verdict it has no words for.
  const [tone, verdict] = VERDICT[position.verdict] ?? VERDICT.unclear;
  const along = (count: number) => `${Math.min(100, (count / aircraft.expected) * 100)}%`;
  return (
    <div className="probation-evidence">
      <span className={`badge ${tone}`}>{verdict}</span>
      {position.verdict === "does_not_fit" && (
        <p className="evidence-hint">
          Delays are off{position.offset_us === null ? "" : ` by ${Math.abs(position.offset_us).toFixed(1)} µs`}. Check
          the receiver and transmitter positions.
        </p>
      )}
      {aircraft.expected > 0 ? (
        <>
          <div className="evidence-matched">
            {aircraft.matched} of {aircraft.expected} aircraft matched
          </div>
          <div className="evidence-chance">
            {/* The words beside it say the same. */}
            <div className="evidence-bar" aria-hidden="true">
              <div className="usage-bar-track">
                <div className="usage-bar-fill" style={{ width: along(aircraft.matched) }} />
              </div>
              <span className="evidence-tick" style={{ left: along(aircraft.chance) }} />
            </div>
            <span className="card-note">by chance alone: {aircraft.chance}</span>
          </div>
        </>
      ) : (
        <div className="evidence-matched">No aircraft to check against yet</div>
      )}
      <div className="card-note">
        Online {formatDuration(evidence.minutes_online * 60)}, {evidence.frames.toLocaleString()} frames
      </div>
      <div className="card-note" title="The average error, and its spread as the root mean square (RMS).">
        <div>
          Delay error {reading(delay.n, delay.mean, "µs")}, spread{NBSP}
          {reading(delay.n, delay.rms)}
        </div>
        <div>
          Doppler error {reading(doppler.n, doppler.mean, "Hz")}, spread{NBSP}
          {reading(doppler.n, doppler.rms)}
        </div>
      </div>
    </div>
  );
}
