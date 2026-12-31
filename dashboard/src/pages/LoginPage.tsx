import { useEffect, useState, type FormEvent } from "react";
import { Navigate, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useAuth } from "../context/AuthContext";
import { api } from "../api/client";
import LoginBack from "../components/LoginBack";
import SignInCode from "../components/SignInCode";
import { signInNext } from "../utils/signInNext";
import { describeFailure, type RequestFailure } from "../utils/requestFailure";
import { forgetRequest, keepRequest, keptRequest } from "../utils/signInRequest";

/** What this card says in place of the helper's own words, for the two
 *  failures it knows more about than a status does: a form with one field, and
 *  the one dependency a sign-in link has. */
const INVALID_EMAIL = "Enter a valid email address";
const MAIL_UNAVAILABLE = "Sign-in by email is unavailable";

const ERROR_ID = "login-email-error";

/** A mail this card has asked for. */
interface Asked {
  email: string;
  /** What its code has to come back with. Null for a mail with the link alone:
   *  the admin console's, and one from a server that sends no codes. */
  request: string | null;
  /** How many more the card has asked for since, to the same address. */
  resent: number;
}

interface LoginPageProps {
  /** Why the card is showing, such as the reason a mailed link did not work. */
  message?: string | null;
  isAdmin?: boolean;
}

export default function LoginPage({ message = null, isAdmin = false }: LoginPageProps) {
  const { user } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  // The page the visitor was on their way to: handed over by whatever sent them
  // here, or, when a dead link renders this card, carried in that link's URL.
  // None on the admin console, whose routes the mailed link cannot open.
  const next = isAdmin ? null : signInNext(location.state?.next ?? searchParams.get("next"));
  const [email, setEmail] = useState("");
  const [sending, setSending] = useState(false);
  // A request this tab made earlier is picked up where it was left, unless a
  // dead link is what brought the card up: then only one made from this card.
  const [asked, setAsked] = useState<Asked | null>(() => {
    const kept = isAdmin || (message && !location.state?.asked) ? null : keptRequest();
    return kept && { ...kept, resent: 0 };
  });
  const [failure, setFailure] = useState<RequestFailure | null>(null);

  // Signed in some other way, such as by the link opened in another tab.
  useEffect(() => {
    if (user) forgetRequest();
  }, [user]);

  // A dead link's address stays in the address bar, so a reload brings its card
  // up again. Marked on the history entry, which a reload keeps as well.
  const mark = Boolean(message && asked?.request && !location.state?.asked);
  useEffect(() => {
    if (mark) navigate(location, { replace: true, state: { ...location.state, asked: true } });
  }, [mark, navigate, location]);

  // Rendered rather than called: a navigation made while rendering updates the
  // router in the middle of this component's render, and the router drops one
  // made on the first render altogether, which left a blank card.
  if (user) return <Navigate to={next ?? "/"} replace />;

  /** Asks for a mail to `address`. Resolves what went wrong, or null once it is
   *  on its way. */
  async function ask(address: string, resent: number, held: string | null = null): Promise<RequestFailure | null> {
    try {
      const answer = await api.requestMagicLink(address, next, held);
      const request = (!isAdmin && answer?.request) || null;
      if (request) keepRequest({ email: address, request });
      else forgetRequest();
      setAsked({ email: address, request, resent });
      return null;
    } catch (err) {
      // The server answers every address alike, with a 202 that covers its own
      // quota as well, so a failure here describes the request or the
      // deployment, never the address. Saying what it was tells nobody which
      // addresses have accounts, and a confirmation in its place would have the
      // person wait for mail that is not coming.
      return describeFailure(err, { invalid: INVALID_EMAIL, unavailable: MAIL_UNAVAILABLE });
    }
  }

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setFailure(null);
    setSending(true);
    setFailure(await ask(email, 0));
    setSending(false);
  }

  function startOver() {
    forgetRequest();
    setAsked(null);
    setEmail("");
  }

  return (
    <div className="login-page">
      <div className="login-card">
        <LoginBack isAdmin={isAdmin} />
        <div className="logo">◉</div>
        <h1>Retina</h1>
        <p className="subtitle">
          {/^\/link(\/|$)/.test(next) ? "Sign in to link your computer" : "Passive Radar Network Dashboard"}
        </p>
        {/* About the link that brought the card up, not the one now on its way. */}
        {message && !asked?.request && <p className="login-error">{message}</p>}
        {asked?.request ? (
          <SignInCode
            key={asked.resent}
            asked={{ email: asked.email, request: asked.request }}
            resent={asked.resent > 0}
            destination={next ?? "/"}
            onResend={() => ask(asked.email, asked.resent + 1, asked.request)}
            onDifferentAddress={startOver}
          />
        ) : asked ? (
          <>
            <p className="login-note">A sign-in link is on its way to {asked.email}.</p>
            <p className="login-note">The link works once and expires in 15 minutes.</p>
            <button type="button" className="login-btn" onClick={startOver}>
              Use a different address
            </button>
          </>
        ) : (
          // noValidate: the server decides what an address is, and its 422 is
          // shown inline. Letting the browser refuse a submit as well would
          // mean two judgements of validity that can disagree.
          <form className="login-form" onSubmit={submit} noValidate>
            <label htmlFor="login-email">Email address</label>
            <input
              id="login-email"
              className="login-input"
              type="email"
              name="email"
              autoComplete="email"
              inputMode="email"
              enterKeyHint="send"
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              // Invalid only when the server said the address was; a rate limit
              // or a dropped connection is no fault of what was typed.
              aria-invalid={failure?.kind === "invalid" || undefined}
              aria-describedby={failure ? ERROR_ID : undefined}
            />
            {failure && (
              <p id={ERROR_ID} className="login-error" role="alert">
                {failure.message}
              </p>
            )}
            <button type="submit" className="login-btn" disabled={sending}>
              {sending ? "Sending…" : "Email me a sign-in link"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
