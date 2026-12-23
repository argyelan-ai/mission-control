/**
 * The one store of an open chat: a pure function of what the server sent.
 *
 * Contract for catching up: `backend/app/services/chat_core/read.py` and the
 * docstring of `GET /chat-record/chats/{id}/entries`. In short:
 * - an entry is replaced only by a newer `rev` of the same id, so a frame that
 *   comes twice or late changes nothing;
 * - `rev` is what this client holds; it moves only together with the entries
 *   that came with it;
 * - `reload`, or a `resetRev` above the held rev, means: entries went without
 *   a trace, load the newest page again.
 *
 * Order is `(ts, seq)`, never the order of arrival (§1.3).
 */
import { canHold, cleanState } from "./clean";
import type { ChatEntry, ChatStateDoc, EntriesPage, LivePart } from "./types";

export interface Position {
  ts: string | null;
  seq: number;
}

export interface ChatStore {
  /** `false` until the first page arrived. */
  loaded: boolean;
  /** Everything received, also entries older than `from`. */
  entries: ReadonlyMap<string, ChatEntry>;
  /** The oldest loaded position; `null` = the beginning of the chat is loaded.
   *  A changed entry before it is kept but not shown: showing it would hide
   *  the gap between it and the loaded part. It appears with its page. */
  from: Position | null;
  rev: number;
  resetRev: number;
  /** The half-written answer: everything not finished, newest frame only. */
  live: LivePart[];
  /** `null` = nothing is known, which is not "idle". */
  state: ChatStateDoc | null;
  /** The held rev is no use any more: load the newest page again. */
  mustReload: boolean;
  /** The chat may not be read any more. */
  gone: boolean;
}

export const EMPTY: ChatStore = {
  loaded: false,
  entries: new Map(),
  from: null,
  rev: 0,
  resetRev: 0,
  live: [],
  state: null,
  mustReload: false,
  gone: false,
};

export type ChatAction =
  /** The newest page: replaces every entry held. */
  | { type: "newest"; page: EntriesPage }
  /** The page right before the oldest loaded entry. */
  | { type: "older"; page: EntriesPage }
  | { type: "entry"; entry: ChatEntry }
  | { type: "caught_up"; rev: number }
  | { type: "live"; parts: LivePart[] }
  | { type: "state"; state: ChatStateDoc }
  | { type: "reload" }
  | { type: "gone" };

/** `(ts, seq)`; an entry without a time sorts last. */
export function comparePosition(a: Position, b: Position): number {
  if (a.ts !== b.ts) {
    if (a.ts === null) return 1;
    if (b.ts === null) return -1;
    return a.ts < b.ts ? -1 : 1;
  }
  return a.seq - b.seq;
}

const positionOf = (e: ChatEntry): Position => ({ ts: e.ts, seq: e.seq });

function merged(held: ReadonlyMap<string, ChatEntry>, incoming: ChatEntry[]): ReadonlyMap<string, ChatEntry> {
  const next = new Map(held);
  for (const e of incoming) {
    if (!canHold(e)) continue;
    const old = next.get(e.id);
    if (!old || e.rev > old.rev) next.set(e.id, e);
  }
  return next;
}

/** Where the loaded part begins after a page (oldest first) was added. */
const startOf = (page: EntriesPage): Position | null =>
  page.hasMore && page.entries.length > 0 ? positionOf(page.entries[0]) : null;

export function reduce(s: ChatStore, a: ChatAction): ChatStore {
  switch (a.type) {
    case "newest":
      return {
        ...s,
        loaded: true,
        entries: merged(new Map(), a.page.entries),
        from: startOf(a.page),
        rev: a.page.rev,
        resetRev: a.page.resetRev,
        state: a.page.state === undefined ? s.state : cleanState(a.page.state),
        mustReload: false,
        gone: false,
      };

    case "older":
      // An older page does not move the held rev (contract above).
      if (a.page.reload || a.page.resetRev > s.rev) return { ...s, mustReload: true };
      return { ...s, entries: merged(s.entries, a.page.entries), from: startOf(a.page) };

    case "entry": {
      const e = a.entry;
      if (!canHold(e)) return s;
      const held = s.entries.get(e.id);
      // A frame from before the last reset can only be a late one: the entry
      // may be deleted by now, and it would come back to life.
      if (e.rev < s.resetRev || (held && held.rev >= e.rev)) return s;
      return { ...s, entries: merged(s.entries, [e]), rev: Math.max(s.rev, e.rev) };
    }

    case "caught_up":
      return a.rev > s.rev ? { ...s, rev: a.rev } : s;

    case "live":
      return { ...s, live: Array.isArray(a.parts) ? a.parts.filter((p) => p && typeof p.key === "string") : [] };

    case "state": {
      const state = cleanState(a.state);
      // Not smaller, because time alone can change it without a new rev.
      return !state || (s.state && state.rev < s.state.rev) ? s : { ...s, state };
    }

    case "reload":
      return { ...s, mustReload: true };

    case "gone":
      return { ...s, gone: true };
  }
}

/** The loaded part of the chat, in its order. */
export function visibleEntries(s: ChatStore): ChatEntry[] {
  const { from } = s;
  const list = [...s.entries.values()];
  return (from ? list.filter((e) => comparePosition(e, from) >= 0) : list).sort(comparePosition);
}
