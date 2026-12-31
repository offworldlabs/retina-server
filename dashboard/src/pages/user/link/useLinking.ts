import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "../../../api/client";
import type { LinkRequest } from "../../../types";
import { describeFailure, refusalCode } from "../../../utils/requestFailure";
import { desktopName, type LinkOption } from "./linkOptions";

/** Why the page can't go on as it was. */
export type Trouble =
  /** The code is wrong or has run out. */
  | { kind: "not_found" }
  /** Answered before: `ours` when an answer sent from here got no reply. */
  | { kind: "answered"; ours: boolean }
  /** The account has all the desktops it can have. */
  | { kind: "full" }
  /** Too many wrong codes. `minutes` is null when the server named no wait. */
  | { kind: "wait"; minutes: number | null }
  /** The answer went out and none came back, so it may have gone through. */
  | { kind: "lost"; message: string }
  /** `answering`: it was the owner's answer that failed, for certain. */
  | { kind: "failed"; answering: boolean; message: string; retryable: boolean }
  /** This server links no computers. */
  | { kind: "off" };

/** The owner's answer: what the computer becomes, or null to refuse it. */
interface Answer {
  request: LinkRequest;
  option: LinkOption | null;
}

type Stage =
  | { at: "reading" }
  /** `gone` says what was chosen a moment ago and can't be any more. */
  | { at: "asking"; request: LinkRequest; gone: string | null }
  | { at: "linked"; option: LinkOption }
  | { at: "refused" }
  /** `repeat` is the answer to send again, null to read the code again. */
  | { at: "trouble"; trouble: Trouble; repeat: Answer | null };

function troubleOf(err: unknown, answering: boolean, unsure: boolean): Trouble {
  switch (refusalCode(err)) {
    case "link_not_found":
      return { kind: "not_found" };
    case "link_answered":
      return { kind: "answered", ours: unsure };
    case "desktop_limit":
      return { kind: "full" };
    case "too_many_tries": {
      // As the server named it: these waits run to minutes, which a page tells
      // rather than sits through.
      const ms = (err as { retryAfterMs?: number | null }).retryAfterMs;
      return { kind: "wait", minutes: ms ? Math.ceil(ms / 60_000) : null };
    }
  }
  const { status, message, retryable } = describeFailure(err);
  if (status === 404) return { kind: "off" };
  // A 4xx is the server's or the proxy's word that nothing was done. Anything
  // else may have reached the app, which could have stored the answer.
  if (answering && !(status >= 400 && status < 500)) return { kind: "lost", message };
  return { kind: "failed", answering, message, retryable };
}

/**
 * One code's way from being read to being answered. Only `answer` links or
 * refuses anything, once for each press.
 *
 * For a component keyed by the code and the account, so that another of either
 * starts from nothing.
 */
export function useLinking(code: string) {
  const [stage, setStage] = useState<Stage>({ at: "reading" });
  const [busy, setBusy] = useState<"linking" | "refusing" | null>(null);
  // The request the page waits for. What lands for an earlier one is dropped:
  // a read the owner's answer has overtaken, or anything after they have left.
  const turn = useRef(0);
  const sending = useRef(false);
  const unsure = useRef(false);
  const opening = useRef<Promise<LinkRequest> | null>(null);

  const read = useCallback(async (asked: Promise<LinkRequest>, gone: string | null = null) => {
    const mine = ++turn.current;
    try {
      const request = await asked;
      if (mine !== turn.current) return;
      setStage((was) => ({ at: "asking", request, gone: was.at === "asking" ? was.gone : gone }));
    } catch (err) {
      if (mine !== turn.current) return;
      setStage({ at: "trouble", trouble: troubleOf(err, false, unsure.current), repeat: null });
    }
  }, []);

  useEffect(() => {
    // Asked for once even where StrictMode runs this twice: wrong codes count
    // against a limit.
    opening.current ??= api.linkRequest(code);
    read(opening.current);
    return () => {
      turn.current += 1;
    };
  }, [code, read]);

  /** Reads the code once more behind the question on screen, whose time has
   *  run out by this browser's clock. Only the server can say it has. */
  const lapse = useCallback(() => {
    if (!sending.current) read(api.linkRequest(code));
  }, [code, read]);

  async function answer(request: LinkRequest, option: LinkOption | null) {
    if (sending.current) return;
    sending.current = true;
    const mine = ++turn.current;
    setBusy(option ? "linking" : "refusing");
    let next: Stage;
    let gone: string | null = null;
    try {
      if (option) await api.approveLink(code, option.choice, option.node?.node_id ?? null);
      else await api.denyLink(code);
      next = option ? { at: "linked", option } : { at: "refused" };
    } catch (err) {
      const refusal = refusalCode(err);
      if (refusal === "link_choice") {
        gone = option?.node
          ? `${desktopName(option.node)} can’t be taken any more.`
          : "This computer can’t be a new node any more.";
        next = { at: "reading" };
      } else if (refusal === "node_blocked") {
        next = { at: "asking", request: { ...request, blocked: true }, gone };
      } else {
        const trouble = troubleOf(err, true, unsure.current);
        unsure.current ||= trouble.kind === "lost";
        const final = trouble.kind === "not_found" || trouble.kind === "full";
        next = { at: "trouble", trouble, repeat: final ? null : { request, option } };
      }
    }
    if (mine !== turn.current) return;
    sending.current = false;
    setBusy(null);
    setStage(next);
    if (gone) read(api.linkRequest(code), gone);
  }

  /** Once more what failed: the same answer, or reading the code. */
  function again() {
    if (stage.at === "trouble" && stage.repeat) {
      answer(stage.repeat.request, stage.repeat.option);
      return;
    }
    setStage({ at: "reading" });
    read(api.linkRequest(code));
  }

  return { stage, busy, answer, again, lapse };
}
