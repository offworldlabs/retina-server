import { useRef, useState } from "react";

interface Props {
  /** What the button says, and what the file's chooser is called. */
  label: string;
  className: string;
  /** Sends the file's content to the server and says what came of it. */
  send: (document: unknown) => Promise<string>;
  /** The import landed, with what came of it; the page reads its data again. */
  onDone: (outcome: string) => void;
  onFailed: (reason: string) => void;
}

/** A button that sends a JSON file kept elsewhere to the server: the fleet's
 *  history or its issues from before the server kept its own. */
export function ImportFile({ label, className, send, onDone, onFailed }: Props) {
  const chooser = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);

  async function take(file: File | undefined) {
    if (!file) return;
    setBusy(true);
    try {
      let document: unknown;
      try {
        document = JSON.parse(await file.text());
      } catch {
        throw new Error(`${file.name} is not a JSON file`);
      }
      onDone(await send(document));
    } catch (error) {
      onFailed(`Not imported: ${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setBusy(false);
      // So the same file can be chosen again.
      if (chooser.current) chooser.current.value = "";
    }
  }

  return (
    <>
      <input
        ref={chooser}
        type="file"
        className="input"
        accept=".json,application/json"
        aria-label={`${label}: choose a file`}
        hidden
        onChange={(e) => void take(e.target.files?.[0])}
      />
      <button type="button" className={className} onClick={() => chooser.current?.click()} disabled={busy}>
        {busy ? "Importing…" : label}
      </button>
    </>
  );
}
