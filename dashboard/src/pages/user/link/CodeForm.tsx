import { useEffect, useRef, useState, type ChangeEvent, type FormEvent } from "react";

import { editCode } from "../../../utils/signInCode";
import { linkCode } from "./linkOptions";

const NOT_A_CODE = "A code has 8 letters, like WDJB-MJHT.";

const NOTES_ID = "desklink-code-notes";
const ERROR_ID = "desklink-code-error";

interface CodeFormProps {
  /** What the field starts with. */
  initial?: string;
  /** What is wrong with it, null when nothing is known to be. */
  refusal?: string | null;
  onCode: (code: string) => void;
}

/** The code typed by hand. Only text that could be a code leaves the form. */
export default function CodeForm({ initial = "", refusal = null, onCode }: CodeFormProps) {
  const [text, setText] = useState(() => editCode(initial, initial.length, "").text);
  // An object of its own for each refusal, so that a second one in the same
  // words takes the focus back as the first did.
  const [problem, setProblem] = useState(() => ({ message: refusal ?? (initial && !linkCode(initial) ? NOT_A_CODE : null) }));
  const field = useRef<HTMLInputElement>(null);

  // After the render, so that a screen reader finds the field already
  // described. On opening as well: the field is all this card has.
  useEffect(() => field.current?.focus(), [problem]);

  function edit(e: ChangeEvent<HTMLInputElement>) {
    const input = e.target;
    const { inputType } = e.nativeEvent as InputEvent;
    const next = editCode(input.value, input.selectionStart ?? input.value.length, text, inputType);
    // Written here rather than left to React, whose own write sends the caret
    // to the end of the field.
    if (next.text !== input.value) {
      input.value = next.text;
      input.setSelectionRange(next.caret, next.caret);
    }
    setText(next.text);
  }

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const code = linkCode(text);
    if (code) onCode(code);
    else setProblem({ message: NOT_A_CODE });
  }

  return (
    <form className="desklink-form" onSubmit={submit} noValidate>
      <label htmlFor="desklink-code" className="desklink-title">
        Type the code from your computer
      </label>
      <p id={NOTES_ID} className="desklink-text">
        The RETINA Node app shows it on the computer you want to link. Don&rsquo;t type a code somebody sent you.
      </p>
      <input
        ref={field}
        id="desklink-code"
        className="input desklink-field"
        type="text"
        name="code"
        autoComplete="off"
        inputMode="text"
        enterKeyHint="go"
        autoCapitalize="characters"
        autoCorrect="off"
        spellCheck={false}
        value={text}
        onChange={edit}
        aria-invalid={problem.message ? true : undefined}
        aria-describedby={problem.message ? ERROR_ID : NOTES_ID}
      />
      {problem.message && (
        <p id={ERROR_ID} className="desklink-error" role="alert">
          {problem.message}
        </p>
      )}
      <div className="desklink-actions">
        <button type="submit" className="btn btn-primary">
          Continue
        </button>
      </div>
    </form>
  );
}
