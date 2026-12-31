import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";

import { Notice } from "../../../components/Notice";
import type { LinkRequest } from "../../../types";
import { formatRelativeTime } from "../../../utils/format";
import { count, desktopName, lastHeard, linkOptions, timeLeft, type LinkOption } from "./linkOptions";

const ERROR_ID = "desklink-choice-error";

interface LinkQuestionProps {
  request: LinkRequest;
  /** What was chosen a moment ago and can't be any more. */
  gone: string | null;
  /** The account the computer would join. */
  email: string;
  busy: "linking" | "refusing" | null;
  /** What the computer becomes, or null to refuse it. */
  onAnswer: (option: LinkOption | null) => void;
  /** The code's time has run out by this browser's clock. */
  onLapse: () => void;
}

/** What asks to be linked, what it can become, and the two answers. Nothing
 *  here is a form, so Enter on a choice sends nothing: only the buttons do. */
export default function LinkQuestion({ request, gone, email, busy, onAnswer, onLapse }: LinkQuestionProps) {
  const { same, fresh, replace, preselected } = linkOptions(request);
  const options = [...same, ...(fresh ? [fresh] : []), ...replace];
  const [picked, setPicked] = useState<string | null>(null);
  // The owner has opened the list of other desktops.
  const [replacing, setReplacing] = useState(false);
  // Counts the presses of Link with nothing chosen.
  const [missed, setMissed] = useState(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const choices = useRef<HTMLFieldSetElement>(null);
  const list = useRef<HTMLDivElement>(null);

  // With no room for a new node, replacing is what most can still do.
  const listed = replacing || !fresh;
  // Whoever opened the list meant one of it, so nothing is chosen for them.
  const chosen = options.find((option) => option.key === picked) ?? (replacing ? null : preselected);

  useEffect(() => heading.current?.focus(), [request.blocked]);
  // After the render, so that a screen reader finds the choice described.
  useEffect(() => {
    if (missed) choices.current?.querySelector("input")?.focus();
  }, [missed]);
  // The list opens above the button that opened it.
  useEffect(() => {
    if (replacing) list.current?.querySelector("input")?.focus();
  }, [replacing]);

  const { now, over } = useClock(request, onLapse);
  const left = timeLeft(request, now);
  const clockRight = left !== null;

  function turn(open: boolean) {
    setReplacing(open);
    setPicked(null);
    setMissed(0);
  }

  const error = missed > 0 && !chosen;
  const radio = (option: LinkOption, title: string, notes: ReactNode) => (
    <label key={option.key} className="desklink-option">
      <input
        type="radio"
        name="desklink-becomes"
        checked={chosen?.key === option.key}
        onChange={() => setPicked(option.key)}
        aria-describedby={error ? ERROR_ID : undefined}
      />
      <span className="desklink-option-text">
        <span className="desklink-option-title">{title}</span>
        {notes}
      </span>
    </label>
  );

  const replaceList = (
    <div ref={list} className="desklink-options">
      {replace.map((option) =>
        radio(
          option,
          desktopName(option.node),
          <>
            <span>{lastHeard(option.node, clockRight)}</span>
            {chosen?.key === option.key && (
              <span>
                The old computer can keep running until this one is set up, then it stops. The name and the history
                stay.
              </span>
            )}
          </>,
        ),
      )}
    </div>
  );

  return (
    <>
      {gone && <Notice>{gone} Nothing was linked. Look again at what this computer is.</Notice>}
      <h2 ref={heading} tabIndex={-1} className="desklink-title">
        <span className="desklink-code">{request.code}</span>{" "}
        {request.blocked ? "This computer can’t be linked" : "Is this the code on your computer’s screen?"}
      </h2>
      {request.blocked && (
        <p className="desklink-text">
          An administrator has blocked this computer&rsquo;s node. If you think that is a mistake, ask the network&rsquo;s
          administrators.
        </p>
      )}

      <dl className="desklink-facts">
        <div>
          <dt>System</dt>
          <dd>{request.system}</dd>
        </div>
        <div>
          <dt>App version</dt>
          <dd>{request.app_version || "Not known"}</dd>
        </div>
        <div>
          <dt>Asked for</dt>
          <dd>{clockRight || over ? formatRelativeTime(request.requested_at) : "In the last 15 minutes"}</dd>
        </div>
        <div>
          <dt>Time left</dt>
          <dd role="timer">{over ? "Checking…" : clockRight ? remaining(left) : "Codes are good for 15 minutes"}</dd>
        </div>
        <div>
          <dt>Joins account</dt>
          <dd>{email}</dd>
        </div>
      </dl>

      {request.same_network === false && (
        <Notice>
          This request came from a different network than yours. Go on only if the computer is somewhere else.
        </Notice>
      )}
      {request.limit_reached && !request.blocked && (
        <div className="notice">
          <p className="notice-text">
            Your account has {count(request.limit, "desktop")}, the most it can have, so this can&rsquo;t be a new node.
            To make room, unlink one on <Link to="/overview">My Nodes</Link>.
          </p>
        </div>
      )}

      {same.length > 0 ? (
        <fieldset ref={choices} className="desklink-choices" disabled={busy !== null}>
          <legend>{same.length > 1 ? "Which computer is it?" : "Is it the same computer?"}</legend>
          <p className="desklink-text">{knownAs(same, clockRight)}</p>
          {error && <Missing />}
          <div className="desklink-options">
            {same.map((option) =>
              radio(
                option,
                same.length > 1 ? `It is ${desktopName(option.node)}` : "It is the same computer",
                <>
                  {same.length > 1 && <span>{lastHeard(option.node, clockRight)}</span>}
                  <span>{goesOn(option)}</span>
                </>,
              ),
            )}
            {fresh &&
              radio(
                fresh,
                "It is another computer",
                <span>
                  It gets a node of its own.
                  {same.some((option) => option.node.online) &&
                    " Choose this for a second computer, or one copied from the first."}
                </span>,
              )}
          </div>
          {listed && replace.length > 0 && (
            <>
              <p className="desklink-text">Or it replaces one of your desktops:</p>
              {replaceList}
            </>
          )}
        </fieldset>
      ) : listed && replace.length > 0 ? (
        <fieldset ref={choices} className="desklink-choices" disabled={busy !== null}>
          <legend>Which desktop does it replace?</legend>
          {error && <Missing />}
          {replaceList}
        </fieldset>
      ) : (
        fresh && (
          <p className="desklink-text">
            It will be linked as a <strong>new node</strong>.
          </p>
        )
      )}
      {fresh && replace.length > 0 && (
        <button type="button" className="desklink-turn" disabled={busy !== null} onClick={() => turn(!replacing)}>
          {!replacing
            ? "This replaces one of my desktops"
            : same.length
              ? "It doesn’t replace a desktop"
              : "Link it as a new node instead"}
        </button>
      )}

      <p className="desklink-text desklink-warning">If you didn&rsquo;t start this yourself, refuse it.</p>
      <div className="desklink-actions">
        {options.length > 0 && (
          <button
            type="button"
            className="btn btn-primary"
            disabled={busy !== null}
            aria-busy={busy === "linking" || undefined}
            onClick={() => (chosen ? onAnswer(chosen) : setMissed(missed + 1))}
          >
            {busy === "linking" ? "Linking…" : "Link this computer"}
          </button>
        )}
        <button
          type="button"
          className="btn btn-secondary"
          disabled={busy !== null}
          aria-busy={busy === "refusing" || undefined}
          onClick={() => onAnswer(null)}
        >
          {busy === "refusing" ? "Refusing…" : "Refuse"}
        </button>
      </div>
    </>
  );
}

function Missing() {
  return (
    <p id={ERROR_ID} className="desklink-error" role="alert">
      Choose one of these first.
    </p>
  );
}

/** Which of the account's nodes the computer has been. */
function knownAs(same: LinkOption[], clockRight: boolean): string {
  if (same.length > 1) return "You have linked this computer before, as more than one node.";
  const { node } = same[0];
  const before = `You have linked this computer before, as ${desktopName(node)}`;
  if (node.online) return `${before}, and ${desktopName(node)} is running right now.`;
  return `${before}. ${lastHeard(node, clockRight)}.`;
}

/** What calling it the same computer does. */
function goesOn({ node }: LinkOption): string {
  const name = desktopName(node);
  if (node.online) return `It becomes ${name}, with its history. The one running now stops once this one is set up.`;
  if (!node.linked) return `You unlinked ${name}. It comes back, with its history.`;
  return `It goes back to ${name}, with its history.`;
}

/** In minutes until the last one, rounded down: never more than there is. */
function remaining(ms: number): string {
  return ms >= 60_000 ? count(Math.floor(ms / 60_000), "minute") : count(Math.floor(ms / 1000), "second");
}

/** The time, each second, for as long as `request` can be counted down.
 *  `over` from the moment it runs out until there is a newer one. */
function useClock(request: LinkRequest, onLapse: () => void) {
  const [now, setNow] = useState(() => Date.now());
  const [lapsed, setLapsed] = useState<LinkRequest | null>(null);
  useEffect(() => {
    // A request already past its end here is not asked about again: the
    // server has just called it live, so it is this clock that is wrong.
    if (timeLeft(request, Date.now()) === null) return;
    const timer = window.setInterval(() => {
      const at = Date.now();
      setNow(at);
      if (at < Date.parse(request.expires_at)) return;
      window.clearInterval(timer);
      setLapsed(request);
      onLapse();
    }, 1000);
    return () => window.clearInterval(timer);
  }, [request, onLapse]);
  return { now, over: lapsed === request };
}
