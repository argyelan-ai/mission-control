/**
 * Messages on their way out of this device, and what was typed but not sent.
 *
 * A message gets its id here, before anything leaves the device, and keeps it
 * for every further attempt. Each one is stored under its own key, so a reload
 * or a second tab loses nothing. It leaves the outbox when the server's entry
 * with that id is in the chat — never by comparing text.
 *
 * Everything here belongs to the person signed in: it carries their id, and
 * `forgetUnsent` removes it all when somebody signs out on this device. A
 * session that merely ran out keeps it: the text is still there after signing
 * in again, and nobody else ever sees it.
 */
import { attachments } from "./clean";
import type { Position } from "./store";
import type { Stop } from "./transport";
import type { Origin, SentAttachment } from "./types";

export type OutboxPhase =
  | "sending"
  /** The server took it; its entry is not here yet. */
  | "accepted"
  /** Certain: the server does not have it. `reason` is a code. */
  | "failed"
  /** No answer, or the question about it was refused: it may have arrived. */
  | "unconfirmed"
  /** Being taken back from the server. Its text here may be a preview. */
  | "returning"
  /** Nobody answered for a while: `reason` is a code; one tap asks again. */
  | "unreturned"
  /** Came back with a stop and is not the operator's own (`from`): it is not
   *  put into the field by itself. */
  | "found"
  /** Nobody can say whether the agent got it, so it is not taken back. The
   *  whole text is here. */
  | "doubtful"
  /** Taken back, but only the beginning of the text is still there. */
  | "part"
  /** Back, with its full text: `to` says where it goes. */
  | "returned";

export interface OutboxItem {
  messageId: string;
  text: string;
  attachments: SentAttachment[];
  /** The last entry that was there when it was sent. */
  after: Position | null;
  createdAt: number;
  phase: OutboxPhase;
  reason?: string;
  /** An attempt went out without an answer: the server may have the message,
   *  whatever it says to a later attempt. */
  unsure?: boolean;
  /** When the last attempt went out. */
  triedAt?: number;
  /** Of a message being taken back: into the field, thrown away (that can be
   *  undone), or back into the chat as "not sent" (it was undone). */
  to?: "field" | "bin" | "chat";
  /** Whose it is, when it is not the operator's. */
  from?: Origin;
  /** `text` is only its beginning. */
  cut?: boolean;
  /** What came back with one stop goes into the field together, in its order. */
  batch?: string;
  /** Its words came back already, without their id. */
  twin?: boolean;
  /** Only a preview of it is known here: it cannot be called seen. */
  unshown?: boolean;
  /** It never left this device: there is nothing to take back. */
  unsent?: boolean;
}

/** The question a text was begun for. */
export interface Aim {
  key: string;
  fingerprint: string | null;
  /** Nothing older was put before it since: it is the answer by itself. */
  sure: boolean;
}

export interface Draft {
  text: string;
  /** It was begun as an answer; it never becomes a message silently. */
  aim?: Aim | null;
  /** Uploaded already; the server keeps them for a day. */
  files: SentAttachment[];
  /** Quoted from answers, whole, in the order chosen; they go out in front of
   *  the text. Missing in a draft stored before quotes were kept apart. */
  quotes?: string[];
}
export interface OtherDraft extends Draft {
  /** `""`: from before every tab had its own. */
  tab: string;
  at: number;
}

/** With its turn it can end nothing else, however late it goes out. */
export type HeldStop = Stop & { turn: string };

export type Told = "incomplete" | "plan";

export interface Outbox {
  /** Nobody has signed out on this device since the chat was opened. */
  valid(): boolean;
  load(): OutboxItem[];
  save(item: OutboxItem): void;
  remove(messageId: string): void;
  /** The ids of the messages written on this device: only their words come
   *  back into its field. */
  written(): string[];
  wrote(messageId: string): void;
  /** A stop that was pressed and has no answer yet, over a reload too. */
  heldStop(): HeldStop | null;
  holdStop(stop: HeldStop | null): void;
  /** What this tab has in its field. */
  draft(): Draft;
  saveDraft(draft: Draft): void;
  /** What stands in the field of other tabs, the newest first. */
  otherDrafts(): OtherDraft[];
  /** Taken over by this tab: gone from the other. */
  dropDraft(tab: string): void;
  /** Does this change of the storage say that this tab's draft was taken? */
  isDraftTaken(e: Pick<StorageEvent, "key" | "newValue">): boolean;
  /** Keys of messages whose words were sent once more as a new message. */
  resent(): string[];
  sentAgain(key: string): void;
  /** Something said once was read on this device: that a part of this chat is
   *  missing, or what plan mode is (once for all chats). */
  told(what: Told): boolean;
  setTold(what: Told): void;
}

const OUTBOX = "chat.outbox.";
const DRAFT = "chat.draft.";
const TOLD = "chat.told.";
const WRITTEN = "chat.written.";
const STOP = "chat.stop.";
const RESENT = "chat.resent.";
/** Of one chat: more never wait at the same time (the agent takes 20). */
const WRITTEN_KEPT = 200;

/** Changed by every signing out. A chat that is still open somewhere (another
 *  tab, a request under way) holds an older one and writes nothing any more. */
const FORGOTTEN = "chat.forgotten";

/** Signing out: no unsent word of anybody stays on this device. */
export function forgetUnsent(storage: Storage): void {
  storage.setItem(FORGOTTEN, `${Date.now()}.${Math.random()}`);
  for (const key of Object.keys(storage)) if ([OUTBOX, DRAFT, TOLD, WRITTEN, STOP, RESENT].some((p) => key.startsWith(p))) storage.removeItem(key);
}

/** A damaged one is left out, it must not hide the others. */
function stored(json: string | null): OutboxItem | null {
  try {
    const item = JSON.parse(json ?? "null") as Partial<OutboxItem> | null;
    if (typeof item?.messageId !== "string" || typeof item.text !== "string" || typeof item.phase !== "string") return null;
    return { ...(item as OutboxItem), attachments: attachments(item.attachments), after: item.after ?? null, createdAt: Number(item.createdAt) || 0 };
  } catch {
    return null;
  }
}

const aimOf = (v: unknown): Aim | null => {
  const a = v as Partial<Aim> | null | undefined;
  return typeof a?.key === "string" ? { key: a.key, fingerprint: typeof a.fingerprint === "string" ? a.fingerprint : null, sure: a.sure === true } : null;
};

const strings = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);

function stopOf(json: string | null): HeldStop | null {
  const s = JSON.parse(json ?? "null") as Partial<HeldStop> | null;
  return typeof s?.stopId === "string" && typeof s.turn === "string" ? { stopId: s.stopId, turn: s.turn, own: strings(s.own), others: strings(s.others) } : null;
}

/** Before every tab had its own, a draft was the bare text. */
function draftOf(stored: string | null): (Draft & { at: number }) | null {
  if (!stored) return null;
  try {
    const d = JSON.parse(stored) as { text?: unknown; files?: unknown; at?: unknown; aim?: unknown; quotes?: unknown } | null;
    if (d && typeof d === "object" && typeof d.text === "string") return { text: d.text, files: attachments(d.files), at: Number(d.at) || 0, aim: aimOf(d.aim), quotes: strings(d.quotes) };
  } catch {
    // the bare text
  }
  return { text: stored, files: [], at: 0 };
}

/** `storage` may be full or forbidden (private window): then the chat works
 *  without surviving a reload. */
export function createOutbox(chatId: string, storage: Storage | null, userId: string, tab: () => string = () => "tab"): Outbox {
  const prefix = `${OUTBOX}${userId}.${chatId}.`;
  const writtenKey = `${WRITTEN}${userId}.${chatId}`;
  const draftBase = `${DRAFT}${userId}.${chatId}`;
  const draftKey = (of = tab()) => (of ? `${draftBase}.${of}` : draftBase);
  const toldKey = (what: Told) => `${TOLD}${userId}.${what}${what === "plan" ? "" : `.${chatId}`}`;
  const resentKey = `${RESENT}${userId}.${chatId}`;
  const attempt = <T>(fn: (s: Storage) => T, fallback: T): T => {
    try {
      return storage ? fn(storage) : fallback;
    } catch {
      return fallback;
    }
  };
  const stopKey = `${STOP}${userId}.${chatId}`;
  /** Of this page: a storage that takes nothing must not make them somebody else's. */
  const here = new Set<string>();
  const kept = (): string[] =>
    attempt((s) => {
      return strings(JSON.parse(s.getItem(writtenKey) ?? "[]"));
    }, []);
  const born = attempt((s) => s.getItem(FORGOTTEN), null);
  const write = (fn: (s: Storage) => void) => attempt((s) => (s.getItem(FORGOTTEN) === born ? fn(s) : undefined), undefined);
  const valid = () => attempt((s) => s.getItem(FORGOTTEN) === born, true);
  return {
    valid,
    load: () =>
      attempt((s) => {
        const items: OutboxItem[] = [];
        for (let i = 0; i < s.length; i++) {
          const key = s.key(i);
          const item = key?.startsWith(prefix) ? stored(s.getItem(key)) : null;
          if (item) items.push(item);
        }
        return items.sort((a, b) => a.createdAt - b.createdAt);
      }, []),
    save: (item) => write((s) => s.setItem(prefix + item.messageId, JSON.stringify(item))),
    remove: (id) => attempt((s) => s.removeItem(prefix + id), undefined),
    written: () => [...new Set([...kept(), ...(valid() ? here : [])])],
    wrote: (id) => {
      here.add(id);
      write((s) => s.setItem(writtenKey, JSON.stringify([...kept().filter((x) => x !== id), id].slice(-WRITTEN_KEPT))));
    },
    resent: () => attempt((s) => strings(JSON.parse(s.getItem(resentKey) ?? "[]")), []),
    sentAgain: (key) => write((s) => s.setItem(resentKey, JSON.stringify([...strings(JSON.parse(s.getItem(resentKey) ?? "[]")), key].slice(-WRITTEN_KEPT)))),
    heldStop: () => attempt((s) => stopOf(s.getItem(stopKey)), null),
    holdStop: (stop) => write((s) => (stop ? s.setItem(stopKey, JSON.stringify(stop)) : s.removeItem(stopKey))),
    told: (what) => attempt((s) => s.getItem(toldKey(what)) !== null, false),
    setTold: (what) => write((s) => s.setItem(toldKey(what), "1")),
    draft: () => attempt((s) => draftOf(s.getItem(draftKey())), null) ?? { text: "", files: [] },
    saveDraft: ({ text, files, aim, quotes = [] }) => write((s) => (text || files.length || quotes.length ? s.setItem(draftKey(), JSON.stringify({ text, files, at: Date.now(), ...(aim ? { aim } : {}), ...(quotes.length ? { quotes } : {}) })) : s.removeItem(draftKey()))),
    otherDrafts: () =>
      attempt((s) => {
        const found: OtherDraft[] = [];
        for (let i = 0; i < s.length; i++) {
          const key = s.key(i) ?? "";
          const of = key === draftBase ? "" : key.startsWith(`${draftBase}.`) ? key.slice(draftBase.length + 1) : null;
          const draft = of === null || of === tab() ? null : draftOf(s.getItem(key));
          if (draft && (draft.text.trim() || draft.files.length || draft.quotes?.length)) found.push({ ...draft, tab: of! });
        }
        return found.sort((a, b) => b.at - a.at);
      }, []),
    dropDraft: (of) => write((s) => s.removeItem(draftKey(of))),
    isDraftTaken: ({ key, newValue }) => key === draftKey() && newValue === null,
  };
}
