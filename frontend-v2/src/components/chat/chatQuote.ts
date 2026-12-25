"use client";

/**
 * chatQuote — "quote this reply" between an assistant message and the composer.
 *
 * The message hands the text (the selection inside it, else the whole reply)
 * to `quote(text)`. The old ChatView appends it to the draft as a Markdown
 * blockquote; the conversation view keeps it beside the draft as a quote card
 * and puts the same blockquote in front of the reply only when it is sent
 * (`withQuotes`), and reads it back from a sent message (`splitQuotes`).
 * Nothing is ever sent by this path.
 *
 * Outside ChatView (a head's transcript, a group card, a test without a
 * provider) the context is `null`, so no button appears where there is no
 * composer to quote into.
 */
import { createContext, useContext } from "react";

export const ChatQuoteContext = createContext<((text: string) => void) | null>(null);

export function useChatQuote(): ((text: string) => void) | null {
  return useContext(ChatQuoteContext);
}

/** The selected text, when the selection lies wholly inside `scope`. */
export function selectionInside(scope: Element | null): string | null {
  const sel = typeof window !== "undefined" ? window.getSelection() : null;
  if (!scope || !sel || sel.isCollapsed || sel.rangeCount === 0) return null;
  if (!sel.anchorNode || !sel.focusNode) return null;
  if (!scope.contains(sel.anchorNode) || !scope.contains(sel.focusNode)) return null;
  const text = sel.toString();
  return text.trim() ? text : null;
}

/** `text` as a Markdown blockquote: every line gets `> ` (a blank line inside
 *  stays part of the quote as `>`). Blank lines at either end are dropped. */
export function toMarkdownQuote(text: string): string {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  while (lines.length > 0 && lines[0].trim() === "") lines.shift();
  while (lines.length > 0 && lines[lines.length - 1].trim() === "") lines.pop();
  return lines.map((line) => (line.trim() === "" ? ">" : `> ${line}`)).join("\n");
}

/** The draft with the quote appended: separated from existing text by one
 *  empty line, followed by an empty line so the reply starts below it. */
export function appendQuote(draft: string, text: string): string {
  const quote = toMarkdownQuote(text);
  if (!quote) return draft;
  const head = draft.replace(/\s+$/, "");
  return `${head ? `${head}\n\n` : ""}${quote}\n\n`;
}

const lines = (text: string) => text.replace(/\r\n?/g, "\n").split("\n");

/** What of `text` is quoted: without empty lines at either end; `""` when only
 *  whitespace is left. */
export function quotedPart(text: string): string {
  const all = lines(text);
  while (all.length > 0 && all[0].trim() === "") all.shift();
  while (all.length > 0 && all[all.length - 1].trim() === "") all.pop();
  return all.join("\n");
}

/** The message that goes out: every quote as its own blockquote, an empty line,
 *  then the reply. Plain Markdown, so any model reads it as a quote. */
export function withQuotes(quotes: readonly string[], reply: string): string {
  return [...quotes.map(toMarkdownQuote), reply].filter(Boolean).join("\n\n");
}

/**
 * The quotes a message begins with, and the rest of it: the reverse of
 * `withQuotes`, also for a message written by hand that begins with `>` lines.
 * Only blockquotes at the very start count, each closed by an empty line or the
 * end; a quote that runs on into a plain line (Markdown's lazy continuation) is
 * left in the text, as is every `>` further down. Nothing is ever dropped.
 */
export function splitQuotes(message: string): { quotes: string[]; text: string } {
  const all = lines(message);
  const quotes: string[] = [];
  let at = 0;
  for (;;) {
    let end = at;
    while (end < all.length && all[end].startsWith(">")) end++;
    if (end === at || (end < all.length && all[end].trim() !== "")) break;
    const quote = all.slice(at, end).map((line) => line.replace(/^> ?/, "")).join("\n");
    if (!quote.trim()) break;
    quotes.push(quote);
    at = end;
    while (at < all.length && all[at].trim() === "") at++;
  }
  return quotes.length ? { quotes, text: all.slice(at).join("\n") } : { quotes, text: message };
}
