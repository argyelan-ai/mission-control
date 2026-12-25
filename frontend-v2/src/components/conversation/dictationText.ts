/**
 * Where a dictated text goes in the draft, and how it is swapped for its
 * smoothed form and back. Pure: the hook holds the state, this holds the rules.
 */

/** The part of a draft that was dictated: `[start, end)` of `text`. */
export interface Piece {
  text: string;
  start: number;
  end: number;
}

/** Puts `said` at `caret`. What was typed stays; one space keeps the words apart. */
export function insertAt(text: string, caret: number | null, said: string): Piece {
  const at = Math.min(Math.max(caret ?? text.length, 0), text.length);
  const before = text.slice(0, at);
  const after = text.slice(at);
  const lead = before && !/\s$/.test(before) ? " " : "";
  const trail = after && !/^\s/.test(after) ? " " : "";
  const start = before.length + lead.length;
  return { text: `${before}${lead}${said}${trail}${after}`, start, end: start + said.length };
}

/** The same draft with the dictated part replaced. */
export function swapPiece(piece: Piece, next: string): Piece {
  return { text: piece.text.slice(0, piece.start) + next + piece.text.slice(piece.end), start: piece.start, end: piece.start + next.length };
}

/** Where the dictated part stands now that the draft may have been edited
 *  around it; `null` when it is gone, was changed, or stands there twice. */
export function findPiece(piece: Piece, text: string): Piece | null {
  if (text === piece.text) return piece;
  const said = piece.text.slice(piece.start, piece.end);
  const at = said ? text.indexOf(said) : -1;
  if (at < 0 || text.indexOf(said, at + 1) >= 0) return null;
  return { text, start: at, end: at + said.length };
}
