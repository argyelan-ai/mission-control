/**
 * The network side of an open chat, addressed by chat only (ADR-117 §8).
 *
 * Reading exists in the backend: `GET …/entries` and `GET …/events`
 * (`docs/specs/chat-entries.md`; the frames `state` and `live` come with the
 * state document). The commands are written down in `docs/specs/chat-commands.md`,
 * which says too what the backend answers today; the development server
 * (`scripts/chat-dev`) answers all of it.
 */
import { BASE_URL, getToken } from "@/lib/authToken";
import { withStreamTicket } from "@/lib/streamTicket";
import { attachments, cleanState, whoOf } from "./clean";
import type { ChatCommandList, ChatEntry, ChatFileList, ChatStateDoc, Delivery, EntriesPage, Known, LivePart, Origin, SentAttachment } from "./types";

/** The server answered "no". `reason` is a code the view translates. */
export interface Stopped {
  /** `false`: the turn it named was over, or not alone (`reason`). The lists
   *  count all the same. */
  stopped?: boolean;
  reason?: string;
  withdrawn?: Withdrawn[];
  kept?: string[];
}

/** All places of the agent are taken: how many there are, and by whom. */
export interface Busy {
  limit: number | null;
  chats: { chatId: string; title: string | null }[];
  /** One of them has finished since: there is a place. */
  free?: boolean;
}

export class Refused extends Error {
  /** `beside`: what stands beside the code (the words of a message, with
   *  `outcome_unknown`). */
  constructor(readonly status: number, readonly reason: string, readonly beside: Partial<Withdrawn> = {}, readonly busy: Busy | null = null) {
    super(`refused: ${status} ${reason}`);
  }
}
/** No answer: the request may or may not have arrived. */
export class Unreachable extends Error {
  /** `beside`: texts a stop had in its hand when nobody knew its outcome any
   *  more (`stop_unknown`). They may stand nowhere else. */
  constructor(message?: string, readonly beside: Stopped = {}, readonly said: Record<string, unknown> = {}) {
    super(message);
  }
}

export type StreamFrame =
  | { type: "entry"; entry: ChatEntry }
  | { type: "caught_up"; rev: number }
  | { type: "live"; parts: LivePart[] }
  | { type: "state"; state: ChatStateDoc }
  | { type: "reload" }
  | { type: "gone" }
  | { type: "ping" };

export interface StreamHandlers {
  onFrame: (frame: StreamFrame) => void;
  /** The connection is gone. Called at most once; it does not reconnect. */
  onClosed: () => void;
}

export interface OutgoingMessage {
  messageId: string;
  text: string;
  attachments: SentAttachment[];
}

export interface Taken {
  delivery: Delivery | null;
  duplicate: boolean;
  /** `/new` and `/clear`: the chat they opened; this one stays as it is. */
  newChat?: { id: string } | null;
}

/** A message that will never reach the agent any more, as it was typed. */
export interface Withdrawn {
  /** `null`: it was sent from the other view, without an id. */
  messageId: string | null;
  text?: string | null;
  attachments?: SentAttachment[] | null;
  /** Whose words they are; `null` = nobody knows. Missing: the server does not
   *  say it yet. */
  origin?: Origin | null;
  /** `text` is only the beginning of so many characters: the server never had
   *  more. */
  chars?: number | null;
}

export interface Stop {
  /** Names the tap: the same one again is the same stop. */
  stopId: string;
  /** Without both lists nothing is taken back: what waits is held, and goes out
   *  with the next message.
   *
   *  The waiting messages this device wrote: they come back to it. What others
   *  wrote stays in the chat as not sent. */
  own?: string[];
  /** Those of others that were seen waiting when it was pressed. What is in
   *  neither list was written after it, and runs. */
  others?: string[];
  /** Only this turn, the one seen at the press: a stop can arrive late, and what
   *  runs by then can be another one, which nobody wanted to stop. A helper that
   *  works on has none. */
  turn?: string;
}

export interface Transport {
  newest(): Promise<EntriesPage>;
  older(before: string): Promise<EntriesPage>;
  /** What changed since a rev, by an ordinary request. Refused when the chat may
   *  not be read any more: an `EventSource` only says "error", so this also
   *  tells a deleted chat from a missing connection. */
  changes(rev: number): Promise<EntriesPage>;
  /** Does another chat work? */
  works(chatId: string): Promise<Known>;
  stream(afterRev: number, handlers: StreamHandlers): () => void;
  /** Sending the same id again never makes a second message (§5.2).
   *  `delivery: null` = accepted, and nobody knows more yet (a chat that is
   *  just opening): neither an error nor delivered. */
  send(message: OutgoingMessage): Promise<Taken>;
  /** `null` = the server does not know this message. */
  /** `newChat`: the chat that was made for it (a draft whose answer was lost). */
  message(messageId: string): Promise<{ delivery: Delivery | null; newChat?: { id: string } } | null>;
  /** Answers a request by the key of its entry (`req:…`). `question`: the
   *  `fingerprint` it had when the operator saw it, if it had one; the server
   *  refuses with `question_changed` when it is another one by now. */
  answer(key: string, action: "accept" | "decline" | "cancel", content?: Record<string, unknown>, question?: string | null): Promise<void>;
  /** Delivers a message of the server once more, with the server's own text. */
  again(messageId: string): Promise<Taken>;
  /** Takes back a message the agent does not have yet; refused otherwise. Can
   *  be asked again: the same answer, with the full text. An id the server does
   *  not know is withdrawn from then on (no text). */
  retract(messageId: string): Promise<Withdrawn | undefined>;
  /** "I have seen it": takes a message out of the queue of which nobody can say
   *  what became of it (`outcome_unknown`). */
  dismiss(messageId: string): Promise<void>;
  /** Stops first, then takes back what waits. `stopId`: one per tap; the same
   *  id again gives the same answer and stops nothing a second time (a server
   *  that does not know it yet ignores it). No answer also when the server says
   *  that nobody knows its outcome (503 `stop_unknown`). */
  cancel(stop: Stop): Promise<Stopped | undefined>;
  setMode(mode: string): Promise<void>;
  /** One of `state.effort.levels`; it counts from the next answer on. What came
   *  of it is `state.effort.confirmed`. */
  setEffort(level: string): Promise<void>;
  /** Tries to start the agent's program now instead of at its next time. */
  openNow(): Promise<void>;
  /** Slash commands of this chat's program (`name` without the slash). */
  commands(signal: AbortSignal): Promise<ChatCommandList>;
  /** Files of this chat's folder matching `query` (empty: shallow first), best
   *  first. Refused with `no_workspace` when the chat has no readable folder. */
  files(query: string, signal: AbortSignal): Promise<ChatFileList>;
  upload(file: File, signal: AbortSignal): Promise<SentAttachment>;
}

const PAGE = 200;
/** Going back in a long chat goes in larger pieces. */
const OLDER_PAGE = 500;
const TIMEOUT_MS = 15_000;
/** A repeated stop waits up to 20 s for the answer of the first one. */
const STOP_TIMEOUT_MS = 25_000;
const UPLOAD_TIMEOUT_MS = 120_000;

/** Whose words they are, as the server says it. `null` stays `null`: it does not
 *  know, and this device may. A word this version does not know is somebody. */
const saidOf = (m: { origin?: unknown; record?: unknown }): Origin | null => (m.origin === null || m.origin === undefined ? null : whoOf(m));

/** Codes for answers without a `reason` of their own. */
const REASON_BY_STATUS: Record<number, string> = {
  401: "signed_out",
  403: "not_allowed",
  // The server does not know the command. A chat that is gone says so itself.
  404: "unknown_command",
  409: "conflict",
  413: "too_large",
  415: "unsupported_file",
  429: "too_many",
};

/** How far this device's clock is off the server's, from the last answer. The
 *  header has whole seconds, so a small difference is none. */
let clockOffset = 0;
export const serverNow = (): number => Date.now() + clockOffset;
function readClock(date: string | null) {
  const off = date ? Date.parse(date) - Date.now() : NaN;
  if (Number.isFinite(off)) clockOffset = Math.abs(off) < 2_000 ? 0 : off;
}

export async function call<T>(path: string, init: RequestInit = {}, timeout = TIMEOUT_MS): Promise<T> {
  const limit = AbortSignal.timeout(timeout);
  let res: Response;
  let body: string;
  try {
    res = await fetch(`${BASE_URL}${path}`, {
      ...init,
      cache: "no-store",
      signal: init.signal ? AbortSignal.any([init.signal, limit]) : limit,
      headers: { Authorization: `Bearer ${getToken()}`, ...(typeof init.body === "string" ? { "Content-Type": "application/json" } : {}) },
    });
    readClock(res.headers.get("Date"));
    body = await res.text();
  } catch (e) {
    throw new Unreachable(String(e));
  }
  if (!res.ok || res.status >= 500) failed(res, body);
  return (body ? JSON.parse(body) : undefined) as T;
}

/** Like `call`, for an answer that is a file (audio): the bytes come back as a
 *  `Blob`; a "no" is told apart exactly as `call` does it. */
export async function callBlob(path: string, init: RequestInit = {}, timeout = TIMEOUT_MS): Promise<Blob> {
  const limit = AbortSignal.timeout(timeout);
  let res: Response;
  let blob: Blob | null = null;
  let body = "";
  try {
    res = await fetch(`${BASE_URL}${path}`, {
      ...init,
      cache: "no-store",
      signal: init.signal ? AbortSignal.any([init.signal, limit]) : limit,
      headers: { Authorization: `Bearer ${getToken()}`, ...(typeof init.body === "string" ? { "Content-Type": "application/json" } : {}) },
    });
    readClock(res.headers.get("Date"));
    if (res.ok) blob = await res.blob();
    else body = await res.text();
  } catch (e) {
    throw new Unreachable(String(e));
  }
  if (!blob || res.status >= 500) failed(res, body);
  return blob;
}

/** What a "no" or a broken server becomes. */
function failed(res: Response, body: string): never {
  // A server that broke, or a proxy answering for one: the request may have
  // been carried out all the same.
  if (res.status >= 500) throw new Unreachable(`HTTP ${res.status}`, {}, detailOf(body));
  const said = detailOf(body);
  throw new Refused(res.status, typeof said.reason === "string" ? said.reason : (REASON_BY_STATUS[res.status] ?? "failed"), { text: typeof said.text === "string" ? said.text : null, attachments: attachments(said.attachments), ...(typeof said.chars === "number" ? { chars: said.chars } : {}), ...("origin" in said ? { origin: saidOf(said) } : {}) }, said.reason === "chats_busy" ? busyOf(said) : null);
}

function detailOf(body: string): Record<string, unknown> {
  try {
    const { detail } = JSON.parse(body) as { detail?: unknown };
    return detail && typeof detail === "object" ? (detail as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

const busyOf = ({ limit, chats }: Record<string, unknown>): Busy => ({
  limit: typeof limit === "number" ? limit : null,
  chats: (Array.isArray(chats) ? chats : []).flatMap((c: { chatId?: unknown; title?: unknown } | null) => (typeof c?.chatId === "string" ? [{ chatId: c.chatId, title: typeof c.title === "string" ? c.title : null }] : [])),
});

const withOrigin = (m: Withdrawn): Withdrawn => ("origin" in m ? { ...m, origin: saidOf(m) } : m);

const chatPath = (chatId: string) => `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}`;
/** Where a sent file can be read again (with the token in the header). */
export const attachmentUrl = (chatId: string, id: string) => `${BASE_URL}${chatPath(chatId)}/attachments/${encodeURIComponent(id)}`;

export function httpTransport(chatId: string): Transport {
  const base = chatPath(chatId);
  const post = <T>(path: string, body: unknown, timeout?: number) => call<T>(`${base}${path}`, { method: "POST", body: JSON.stringify(body) }, timeout);
  const messagePath = (id: string) => `${base}/messages/${encodeURIComponent(id)}`;
  return {
    newest: () => call(`${base}/entries?limit=${PAGE}`),
    older: (before) => call(`${base}/entries?limit=${OLDER_PAGE}&before=${encodeURIComponent(before)}`),
    changes: (rev) => call(`${base}/entries?limit=${PAGE}&after_rev=${rev}`),
    works: async (other) => (cleanState((await call<EntriesPage>(`${chatPath(other)}/entries?limit=1`)).state)?.working ?? "unknown"),
    stream: (afterRev, handlers) => openStream(`${BASE_URL}${base}/events?after_rev=${afterRev}`, handlers),
    send: ({ messageId, text, attachments }) => post("/messages", { messageId, text, attachments: attachments.map((a) => a.id) }),
    message: async (id) => {
      try {
        return await call(messagePath(id));
      } catch (e) {
        if (e instanceof Refused && e.reason === "message_unknown") return null;
        throw e;
      }
    },
    again: (id) => call(`${messagePath(id)}/again`, { method: "POST" }),
    retract: async (id) => {
      const back = await call<Withdrawn | undefined>(messagePath(id), { method: "DELETE" });
      return back && withOrigin(back);
    },
    dismiss: (id) => call(`${messagePath(id)}/dismiss`, { method: "POST" }),
    cancel: async ({ stopId, own, others, turn }) => {
      const texts = (said: Stopped): Stopped => ({ ...(said.stopped === false ? { stopped: false, reason: String(said.reason ?? "") } : {}), withdrawn: Array.isArray(said.withdrawn) ? said.withdrawn.filter((m) => m && typeof m === "object").map(withOrigin) : [], kept: Array.isArray(said.kept) ? said.kept.filter((k) => typeof k === "string") : [] });
      try {
        const said = await post<Stopped | undefined>("/cancel", { ...(own ? { takeBack: own, others } : {}), stopId, ...(turn ? { turn } : {}) }, STOP_TIMEOUT_MS);
        return said && texts(said);
      } catch (e) {
        if (!(e instanceof Unreachable)) throw e;
        // Its id could not be stored, so nobody was asked: nothing is stopped.
        if (e.said.reason === "not_stored") throw new Refused(503, "not_stored");
        throw e.said.reason === "stop_unknown" ? new Unreachable(e.message, texts(e.said), e.said) : e;
      }
    },
    answer: (key, action, content, question) => post(`/requests/${encodeURIComponent(key)}/answer`, { action, content, ...(question ? { question } : {}) }),
    setMode: (mode) => post("/mode", { mode }),
    setEffort: (level) => post("/effort", { level }),
    openNow: () => post("/open", {}),
    commands: (signal) => call(`${base}/commands`, { signal }),
    files: (query, signal) => call(`${base}/files?q=${encodeURIComponent(query)}`, { signal }),
    upload: (file, signal) => {
      const form = new FormData();
      form.append("file", file);
      return call(`${base}/attachments`, { method: "POST", body: form, signal }, UPLOAD_TIMEOUT_MS);
    },
  };
}

/** Twice the server's ping interval (15 s) and a bit: silence beyond that is a
 *  dead connection the browser has not noticed. */
const SILENCE_MS = 35_000;

/**
 * One connection to the live stream. Not `useSSE`: a reconnect here has to ask
 * from the rev held at that moment, so the address changes every time, and the
 * caller decides when to connect.
 */
function openStream(url: string, { onFrame, onClosed }: StreamHandlers): () => void {
  let source: EventSource | null = null;
  let done = false;
  let silence: ReturnType<typeof setTimeout> | undefined;
  const stop = () => {
    done = true;
    clearTimeout(silence);
    source?.close();
  };
  const lost = () => {
    if (done) return;
    stop();
    onClosed();
  };
  const heard = () => {
    clearTimeout(silence);
    silence = setTimeout(lost, SILENCE_MS);
  };
  heard();
  withStreamTicket(url).then((ticketed) => {
    if (done) return;
    source = new EventSource(ticketed, { withCredentials: true });
    // A ticket is good for one connection: the browser's own retry would fail.
    source.onerror = lost;
    const on = (name: string, toFrame: (data: never) => StreamFrame) =>
      source!.addEventListener(name, (e) => {
        if (done) return;
        heard();
        let frame: StreamFrame;
        try {
          frame = toFrame(JSON.parse((e as MessageEvent<string>).data) as never);
        } catch {
          // Skipping it would leave a gap nobody sees: ask again from the held rev.
          return lost();
        }
        onFrame(frame);
      });
    on("entry", (entry: ChatEntry) => ({ type: "entry", entry }));
    on("caught_up", ({ rev }: { rev: number }) => ({ type: "caught_up", rev }));
    on("live", ({ parts }: { parts: LivePart[] }) => ({ type: "live", parts }));
    on("state", (state: ChatStateDoc) => ({ type: "state", state }));
    on("reload", () => ({ type: "reload" }));
    on("gone", () => ({ type: "gone" }));
    on("ping", () => ({ type: "ping" }));
  }, lost);
  return stop;
}
