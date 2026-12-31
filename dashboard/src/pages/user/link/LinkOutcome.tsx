import { useEffect, useRef, type ReactNode } from "react";
import { Link } from "react-router-dom";

import { count, desktopName, type LinkOption } from "./linkOptions";
import type { Trouble } from "./useLinking";

interface OutcomeProps {
  title: string;
  /** `alert` for what went wrong, `status` for what was done. */
  role?: "status" | "alert";
  /** Changes with each new outcome, which takes the focus even when it reads
   *  as the last one did. */
  of?: unknown;
  /** The ways on from here. */
  actions: ReactNode;
  children: ReactNode;
}

/** The card once there is nothing left to decide, or something in the way. */
function Outcome({ title, role, of, actions, children }: OutcomeProps) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), [of]);
  return (
    <>
      <h2 ref={heading} tabIndex={-1} className="desklink-title">
        {title}
      </h2>
      <div role={role} className="desklink-outcome">
        {children}
      </div>
      <div className="desklink-actions">{actions}</div>
    </>
  );
}

function ToMyNodes({ quiet = false }: { quiet?: boolean }) {
  return (
    <Link to="/overview" className={`btn ${quiet ? "btn-secondary" : "btn-primary"}`}>
      Go to My Nodes
    </Link>
  );
}

function AnotherCode({ quiet = false }: { quiet?: boolean }) {
  return (
    <Link to="/link" className={`btn ${quiet ? "btn-secondary" : "btn-primary"}`}>
      Type another code
    </Link>
  );
}

export function Unavailable() {
  return (
    <Outcome title="Linking a computer isn’t available here" actions={<ToMyNodes />}>
      <p>Nothing on your account has changed.</p>
    </Outcome>
  );
}

export function Linked({ option, email }: { option: LinkOption; email: string }) {
  return (
    <Outcome title="Go back to your computer" role="status" of={option} actions={<ToMyNodes />}>
      <p>
        <span className="badge online">Linked</span> The computer now belongs to the account{" "}
        <strong>{email}</strong>.
      </p>
      {(option.choice === "replace" || option.node?.online) && (
        <p>
          Until this computer is set up, the old one can keep running as {desktopName(option.node)}. Then it stops.
        </p>
      )}
      <p>If its setup is still open, finish it there. If it is set up already, there is nothing more to do.</p>
      <p>
        The node then appears in My Nodes, on probation: its data stays out of the network&rsquo;s solves, the archive
        and the public map until an administrator has approved it.
      </p>
    </Outcome>
  );
}

export function Refused() {
  return (
    <Outcome title="Refused. Nothing was linked" role="status" actions={<AnotherCode />}>
      <p>If it was your computer after all, get a new code on it and type that one here.</p>
    </Outcome>
  );
}

interface InTheWayProps {
  trouble: Exclude<Trouble, { kind: "not_found" }>;
  busy: "linking" | "refusing" | null;
  onAgain: () => void;
}

/** What came in the way, and what to do next. */
export function InTheWay({ trouble, busy, onAgain }: InTheWayProps) {
  const again = (label = "Try again") => (
    <button
      type="button"
      className="btn btn-primary"
      disabled={busy !== null}
      aria-busy={busy !== null || undefined}
      onClick={onAgain}
    >
      {busy === "linking" ? "Linking…" : busy === "refusing" ? "Refusing…" : label}
    </button>
  );
  switch (trouble.kind) {
    case "off":
      return <Unavailable />;
    case "answered":
      return (
        <Outcome title="This code has already been answered" role="alert" of={trouble} actions={<AnotherCode />}>
          <p>
            {trouble.ours
              ? "Your answer had gone through, or somebody answered it elsewhere. Look at your computer: it says whether it is linked."
              : "If you have just linked this computer, its own screen says so. If not, get a new code on it."}
          </p>
        </Outcome>
      );
    case "full":
      return (
        <Outcome
          title="Your account has no room for another desktop"
          role="alert"
          of={trouble}
          actions={
            <>
              {again("Look again")}
              <ToMyNodes quiet />
            </>
          }
        >
          <p>
            Nothing was linked. Unlink a desktop on My Nodes, then look again. You can also choose which of your desktops
            this computer replaces.
          </p>
        </Outcome>
      );
    case "wait":
      return (
        <Outcome title="Too many codes that didn’t work" role="alert" of={trouble} actions={again()}>
          <p>
            Wait {trouble.minutes === null ? "a few minutes" : count(trouble.minutes, "minute")}, then try again. Your
            computer can show you a new code meanwhile.
          </p>
        </Outcome>
      );
    case "lost":
      return (
        <Outcome title="We don’t know if your answer went through" role="alert" of={trouble} actions={again()}>
          <p>{trouble.message}</p>
          <p>Trying again is safe. Your computer&rsquo;s screen also says whether it is linked.</p>
        </Outcome>
      );
    case "failed":
      return (
        <Outcome
          title={trouble.answering ? "Your answer didn’t go through" : "We couldn’t check the code"}
          role="alert"
          of={trouble}
          actions={trouble.retryable ? again() : <AnotherCode />}
        >
          <p>{trouble.message}</p>
        </Outcome>
      );
  }
}
