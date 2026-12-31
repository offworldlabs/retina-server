import { useEffect, useRef, useState, type ChangeEvent, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { useAuth } from "../context/AuthContext";
import { api } from "../api/client";
import { describeFailure, type RequestFailure } from "../utils/requestFailure";
import { codeLetters, editCode, isCode } from "../utils/signInCode";
import { forgetRequest, type SignInRequest } from "../utils/signInRequest";

const NOT_A_CODE = "The code has 8 letters, like WDJB-MJHT.";

const NOTES_ID = "login-code-notes";
const ERROR_ID = "login-code-error";

/** The refusals after which no code of this request can work. */
const FINAL = ["expired", "too_many_tries"];

/** Why the server turned a code down, in its own words, which are written for
 *  this card. Null for any other failure. */
function refusalOf(err: unknown): { reason: string; message: string } | null {
  const detail = (err as { body?: { detail?: any } } | null)?.body?.detail;
  return typeof detail?.reason === "string" && typeof detail.message === "string" ? detail : null;
}

interface SignInCodeProps {
  asked: SignInRequest;
  /** The mail is one more, asked for from this card. */
  resent: boolean;
  /** The page to open once signed in. */
  destination: string;
  /** Asks for another mail, and resolves what went wrong or null. Once it has
   *  gone out the parent draws this afresh, for the new request. */
  onResend: () => Promise<RequestFailure | null>;
  onDifferentAddress: () => void;
}

/**
 * The card once a mail with a link and a code is on its way: the code can be
 * typed here, for whoever reads their mail on another device.
 */
export default function SignInCode({ asked, resent, destination, onResend, onDifferentAddress }: SignInCodeProps) {
  const { signIn, whenSignedOut } = useAuth();
  const navigate = useNavigate();
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState<"signing-in" | "sending" | null>(null);
  // `field`: what was typed is at fault, rather than the connection or a limit.
  const [problem, setProblem] = useState<{ message: string; field: boolean } | null>(null);
  // No code of this request can work any more, so only a new mail helps.
  const [dead, setDead] = useState(false);
  const field = useRef<HTMLInputElement>(null);
  const resendButton = useRef<HTMLButtonElement>(null);
  const mounted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // To whatever puts it right: the field, or with that gone the new mail. After
  // the render, so that a screen reader finds the field already described.
  useEffect(() => {
    if (dead) resendButton.current?.focus();
    else if (problem?.field) field.current?.focus();
  }, [dead, problem]);

  function edit(e: ChangeEvent<HTMLInputElement>) {
    const input = e.target;
    const { inputType } = e.nativeEvent as InputEvent;
    const { text, caret } = editCode(input.value, input.selectionStart ?? input.value.length, code, inputType);
    // Written here rather than left to React, whose own write sends the caret
    // to the end of the field.
    if (text !== input.value) {
      input.value = text;
      input.setSelectionRange(caret, caret);
    }
    setCode(text);
  }

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (busy) return;
    const letters = codeLetters(code);
    if (!isCode(letters)) {
      setProblem({ message: NOT_A_CODE, field: true });
      return;
    }
    setProblem(null);
    setBusy("signing-in");
    try {
      // After any sign-out in flight, whose answer would delete the session
      // cookie this one is about to set.
      await whenSignedOut();
      if (!mounted.current) return;
      const { user } = await api.consumeSignInCode(asked.request, letters);
      // The browser holds the session from here on, so the app is told even if
      // the person has left the card meanwhile. Only the card moves the page.
      signIn(user);
      if (mounted.current) navigate(destination, { replace: true });
    } catch (err) {
      const refusal = refusalOf(err);
      if (FINAL.includes(refusal?.reason)) {
        forgetRequest();
        setDead(true);
      }
      setProblem({
        message: refusal?.message ?? describeFailure(err).message,
        field: refusal?.reason === "wrong_code",
      });
    } finally {
      setBusy(null);
    }
  }

  async function resend() {
    setBusy("sending");
    const failure = await onResend();
    if (failure) setProblem({ message: failure.message, field: false });
    setBusy(null);
  }

  const error = problem && (
    <p id={ERROR_ID} className="login-error" role="alert">
      {problem.message}
    </p>
  );

  return (
    <>
      {dead ? (
        error
      ) : (
        <>
          <div id={NOTES_ID}>
            <p className="login-note">A sign-in link and a code are on their way to {asked.email}.</p>
            <p className="login-note">
              Open the link on this device, or type the code here. Both work once and expire in 15 minutes.
            </p>
            {resent && (
              <p className="login-note login-sent" role="status">
                Sent. Use the code in the newest mail.
              </p>
            )}
          </div>
          <form className="login-form login-code-form" onSubmit={submit} noValidate>
            <label htmlFor="login-code">Enter the code</label>
            <input
              ref={field}
              id="login-code"
              className="login-input login-code"
              type="text"
              name="code"
              autoComplete="one-time-code"
              autoFocus
              inputMode="text"
              enterKeyHint="go"
              autoCapitalize="characters"
              autoCorrect="off"
              spellCheck={false}
              value={code}
              onChange={edit}
              aria-invalid={problem?.field || undefined}
              aria-describedby={problem ? ERROR_ID : NOTES_ID}
            />
            {error}
            <button type="submit" className="login-btn" disabled={busy !== null}>
              {busy === "signing-in" ? "Signing in…" : "Sign in"}
            </button>
          </form>
        </>
      )}
      <button
        ref={resendButton}
        type="button"
        className={dead ? "login-btn" : "login-btn secondary"}
        disabled={busy !== null}
        onClick={resend}
      >
        {busy === "sending" ? "Sending…" : "Send a new mail"}
      </button>
      <button type="button" className="login-btn secondary" disabled={busy !== null} onClick={onDifferentAddress}>
        Use a different address
      </button>
    </>
  );
}
