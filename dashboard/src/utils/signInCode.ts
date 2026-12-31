/** What a code is made of: eight letters, or sixteen, from an alphabet with no
 *  vowels and no Y, so a code is never a word and holds no look-alikes. */
const CODE = /^(?:[BCDFGHJKLMNPQRSTVWXZ]{8}){1,2}$/;

/** What a mail client or a hand puts between the letters: spaces and dashes of
 *  any kind, the minus sign, and the invisible marks a copied line can carry. */
const SEPARATORS = /[\s\p{Pd}\p{Cf}\u2212]/gu;

/** `text` as the server reads a code. Only separators are dropped, so that
 *  anything else a person typed stays where they can see it. */
export function codeLetters(text: string): string {
  return text.replace(SEPARATORS, "").toUpperCase();
}

/** Whether `letters` could be a code at all, which saves a try on one that could not. */
export function isCode(letters: string): boolean {
  return CODE.test(letters);
}

/** In fours with a dash between, as the mail sets it. */
export function grouped(letters: string): string {
  return letters.replace(/.{4}(?=.)/g, "$&-");
}

/**
 * What the code field shows after an edit that took it from `before` to `raw`,
 * and where its caret goes: behind the letter it was behind, since the dashes
 * may have moved around it. `inputType` is the edit's, from its InputEvent.
 */
export function editCode(raw: string, caret: number, before: string, inputType?: string) {
  let letters = codeLetters(raw);
  let at = codeLetters(raw.slice(0, caret)).length;
  // A key that deletes one character and met a dash has deleted nothing, and
  // the dash comes straight back. The letter beyond it is the one meant.
  const back = inputType === "deleteContentBackward";
  if ((back || inputType === "deleteContentForward") && letters === codeLetters(before)) {
    if (back) at -= 1;
    letters = letters.slice(0, at) + letters.slice(at + 1);
  }
  return { text: grouped(letters), caret: grouped(letters.slice(0, at)).length };
}
