/**
 * The `/` command menu of the composer draft — pure text logic, no UI.
 *
 * The list belongs to a word that stands at the very start of the draft and
 * begins with `/`: the word after the `/` holds letters, digits, `-`, `_` and
 * `:` only. `/usr/bin`, a `/` in the middle of a text, and a word followed by
 * a space are no command. Choosing replaces the word with `/<name>` and a
 * space; the text stays plain, the program reads the command.
 */
import type { ChatCommand } from "@/lib/chatCore/types";

export interface SlashToken {
  /** Index of the `/` (always 0). */
  start: number;
  /** Index just after the word the `/` begins. */
  end: number;
  /** What was typed after the `/` up to the caret. */
  query: string;
}

const NAME_CHAR = /[A-Za-z0-9_:-]/;
const SPACE = /\s/;

export function findSlashToken(text: string, caret: number): SlashToken | null {
  if (text[0] !== "/" || caret < 1) return null;
  for (let i = 1; i < caret; i += 1) if (!NAME_CHAR.test(text[i])) return null;
  let end = caret;
  while (end < text.length && NAME_CHAR.test(text[end])) end += 1;
  if (end < text.length && !SPACE.test(text[end])) return null;
  return { start: 0, end, query: text.slice(1, caret) };
}

/** What stands in the text for a command: `/<name>`. */
export function commandText(name: string): string {
  return `/${name}`;
}

export function insertCommand(text: string, token: SlashToken, name: string): { text: string; caret: number } {
  const after = text.slice(token.end);
  const word = commandText(name);
  const glue = after.length > 0 && SPACE.test(after[0]) ? "" : " ";
  const next = `${text.slice(0, token.start)}${word}${glue}${after}`;
  return { text: next, caret: token.start + word.length + (glue ? 1 : 0) };
}

/** Words the chat itself understands; the server leaves them out of the list. */
const OWN_WORDS = new Set(["new", "clear", "context"]);

/**
 * May Enter put `command` in place of the typed word without an arrow key
 * before it? Not when the word is complete already (Enter sends it), and not
 * when only the description matches: `/clear` must never become another command.
 */
export function enterCompletes(query: string, command: ChatCommand): boolean {
  const q = query.toLowerCase();
  const name = command.name.toLowerCase();
  return q !== "" && !OWN_WORDS.has(q) && name !== q && name.includes(q);
}

/** Best match first: the name is the query, begins with it, holds it, the
 *  description holds it. Each group keeps the program's order. */
export function searchCommands(commands: ChatCommand[], query: string): ChatCommand[] {
  const q = query.toLowerCase();
  const exact: ChatCommand[] = [];
  const begins: ChatCommand[] = [];
  const inside: ChatCommand[] = [];
  const described: ChatCommand[] = [];
  for (const command of commands) {
    const name = command.name.toLowerCase();
    if (name === q) exact.push(command);
    else if (name.startsWith(q)) begins.push(command);
    else if (name.includes(q)) inside.push(command);
    else if (command.description?.toLowerCase().includes(q)) described.push(command);
  }
  return [...exact, ...begins, ...inside, ...described];
}
