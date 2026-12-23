"use client";

/**
 * A further chat of an agent (chats slice S2, ADR-103/ADR-105), read from
 * MC's chat record and shaped like `useChatStream`'s result, so `ChatView`
 * renders it with the same rows as the agent's own chat.
 *
 * - The URL names it: `/sessions?agent=<id>&chat=<record chat id>`.
 * - Its events come from `GET /chat-record/chats/{id}/history` (the record
 *   holds what the chat daemon wrote for that chat), read again on a short
 *   interval while the chat is open — faster right after a send.
 * - The answer being written streams in live, exactly like in the agent's
 *   own chat: `GET /chat-record/chats/{id}/stream` carries the chat's
 *   `preview` / `tool_output` events (the record never holds them) into the
 *   same reducer. Before 04.12.2026 there was no stream here and a further
 *   chat showed its answer only once it was complete.
 * - Sending goes to the agent's existing input route with `chatId`.
 * - The record answers 404 `chat_record_disabled` while `CHAT_RECORD_ENABLED`
 *   is off: then `disabled` is true and the caller shows the agent's own chat
 *   exactly as before. A 404 for a chat that is not there (archived, deleted,
 *   not visible) is `missing` instead — the caller drops `&chat=` so the URL
 *   never names a chat the screen does not show.
 * - The composer's effort chip reads the chat's own thinking level and
 *   levels from `GET /agents/{agent}/chat/effort?chatId=` (the agent is the
 *   chat's `legacyAgentId` in the record list) — the agent's own chat gets
 *   the same block inside its history's `capabilities`. Read again when the
 *   chat's turn ends (its session may have opened or switched model).
 * - Taking back a queued message drops its local row at once
 *   (`withdrawQueued`), the same as in the agent's own chat; the caller
 *   empties the daemon's queue for this chat (`queue/clear` with `chatId`).
 * - No live state frame exists for a further chat, so "Sent" ends on the
 *   first sign the agent took the turn (any non-user row after the send),
 *   with a hard ceiling; echoes age to "unconfirmed" like in the agent's
 *   own chat (`markUnconfirmedEchoes`).
 *
 * Plain fetches, no react-query: ChatView renders without a QueryClient in
 * many tests, and one small poll does not need a cache.
 */
import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { request, sseUrls, type RecordChat } from "@/lib/api";
import { useSSE } from "@/lib/sse";
import { chatUrl } from "@/lib/chatHistory";
import { buildChatList } from "@/lib/chatList";
import type { ChatCapabilities, ChatEvent, StateEvent } from "@/lib/chatTypes";
import {
  chatReducer,
  createInitialChatState,
  ECHO_RETRY_DELAY_MS,
  markEchoRetried,
  markEchoStarting,
  markUnconfirmedEchoes,
  reconcilePendingEchoes,
  sendAwaitsAnswer,
  takeQueuedEchoes,
  withdrawPendingEcho,
  type ChatReducerState,
  type PendingEcho,
  type UseChatStreamResult,
} from "@/hooks/useChatStream";

/** Read again this often while the chat is open and quiet. */
export const RECORD_CHAT_POLL_MS = 5_000;
/** …and this often from a send until the answer is in the record. */
export const RECORD_CHAT_FAST_POLL_MS = 1_500;
/** How much of the chat the first read brings (the backend allows up to 1000). */
export const RECORD_CHAT_PAGE = 500;
/** How much each poll after that brings: only the tail, merged by event id —
 *  a busy coding chat's 500 rows can be megabytes, every few seconds, on a
 *  phone. A poll page with nothing known in it is a gap: read the full page. */
export const RECORD_CHAT_POLL_PAGE = 50;
/** "Sent" never outlives this without any sign of the turn (the record has
 *  no live state to end it otherwise). */
export const RECORD_CHAT_AWAIT_CEILING_MS = 120_000;
/** A send made just before the first read may be in it; a user line in that
 *  read only matches an echo when it is not older than the send by more
 *  than this (clock skew between browser and backend). */
const SEED_MATCH_SKEW_MS = 60_000;
/** Rows that show the agent took the turn — same set as the agent's own chat
 *  (useChatStream), minus `usage`, which can belong to the previous turn. */
const TURN_SIGNS = new Set(["state", "tool", "thinking", "message", "preview", "tool_output"]);

export type RecordHistoryPage = {
  events: { id: string; seq: number; sessionId: string; event: ChatEvent }[];
  hasMore: boolean;
  chat?: {
    id: string;
    title: string;
    harness: string | null;
    /** Picked model, else the runtime's current one (backend follow_models). */
    model: string | null;
    modelPinned?: boolean;
    /** The chat's turn, read from its own session file (`chat_turn_state`):
     *  busy = a turn runs, idle = it ended, stale = no sign of life. */
    turnState?: "busy" | "idle" | "stale" | null;
    turnStateAt?: string | null;
    paused?: boolean;
  };
};

/** The URL of a further chat on the sessions page. */
export function furtherChatHref(agentId: string, chatId: string): string {
  return `${chatUrl("agent", agentId)}&chat=${encodeURIComponent(chatId)}`;
}

/** The record is off (404 `chat_record_disabled`): the caller shows the agent's own chat. */
export function isRecordOff(err: unknown): boolean {
  return err instanceof Error && err.message.startsWith("API 404") && err.message.includes("chat_record_disabled");
}

/** Any other 404 of the history: this chat is not there (or not for this user). */
export function isChatMissing(err: unknown): boolean {
  return err instanceof Error && err.message.startsWith("API 404") && !isRecordOff(err);
}

/** The id of the chat a `/new` opened — the input route's 201 `{"newChat": …}`. */
export function newChatIdOf(res: unknown): string | null {
  if (!res || typeof res !== "object") return null;
  const chat = (res as { newChat?: unknown }).newChat;
  if (!chat || typeof chat !== "object") return null;
  const id = (chat as { id?: unknown }).id;
  return typeof id === "string" && id.length > 0 ? id : null;
}

/** Text into a further chat: the agent's input route with `chatId`. Same
 *  CRLF normalising as `api.chat.sendText`. Resolves to the response body
 *  (`{"newChat": …}` after a `/new`), or undefined on 204. */
export function sendToChat(agentId: string, chatId: string, text: string): Promise<unknown> {
  return request<unknown>(`/api/v1/agents/${agentId}/chat/input`, {
    method: "POST",
    body: JSON.stringify({ text: text.replace(/\r\n/g, "\n").replace(/\r/g, "\n"), chatId }),
  });
}

/** The effort block of one further chat (its own levels and level). */
export function fetchChatEffort(agentId: string, chatId: string): Promise<ChatCapabilities> {
  return request<ChatCapabilities>(
    `/api/v1/agents/${encodeURIComponent(agentId)}/chat/effort?chatId=${encodeURIComponent(chatId)}`,
  );
}

export function fetchRecordHistory(chatId: string, limit = RECORD_CHAT_PAGE): Promise<RecordHistoryPage> {
  return request<RecordHistoryPage>(
    `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/history?limit=${limit}`,
  );
}

/** Page size and page cap of an earlier session read (the record allows
 *  1000 per page; the reducer keeps MAX_CHAT_EVENTS). */
export const RECORD_SESSION_PAGE = 1_000;
export const RECORD_SESSION_MAX_PAGES = 3;

/**
 * One earlier session of a chat (ADR-106 §4, read only): its newest page,
 * and further back until the row `around` is in it (a search hit), at most
 * RECORD_SESSION_MAX_PAGES pages. Rows come oldest first.
 */
export async function fetchSessionHistory(
  chatId: string,
  sessionId: string,
  around: string | null,
): Promise<RecordHistoryPage> {
  const rows: RecordHistoryPage["events"] = [];
  let before: string | null = null;
  let hasMore = false;
  let chat: RecordHistoryPage["chat"];
  for (let i = 0; i < RECORD_SESSION_MAX_PAGES; i++) {
    const q = new URLSearchParams({ limit: String(RECORD_SESSION_PAGE), sessionId });
    if (before) q.set("before", before);
    const page = await request<RecordHistoryPage>(
      `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/history?${q.toString()}`,
    );
    const got = page.events ?? [];
    chat = chat ?? page.chat;
    rows.unshift(...got);
    hasMore = !!page.hasMore;
    if (!around || got.some((r) => r.id === around) || !hasMore || got.length === 0) break;
    before = got[0].id;
  }
  return { events: rows, hasMore, chat };
}

export type RecordChatOptions = {
  /** Read only this earlier session of the chat (no polling, no sending). */
  sessionId?: string | null;
  /** …far enough back that this row is in it. */
  around?: string | null;
};

function tsMs(ev: ChatEvent): number | null {
  const ts = (ev as { ts?: unknown }).ts;
  if (typeof ts !== "string") return null;
  const ms = Date.parse(ts);
  return Number.isFinite(ms) ? ms : null;
}

/** An echo still on its way (counts for the fast poll); "unconfirmed" is not. */
function inFlight(e: PendingEcho): boolean {
  return e.status !== "unconfirmed";
}

/**
 * The header name of a further chat — the same words its row in the chat
 * list carries ("Cody · chat 2", or its own title), so the open chat and its
 * row never disagree. null when the record does not list it (yet).
 */
export function furtherChatLabel(
  chats: RecordChat[],
  agent: { id: string; name: string },
  chatId: string,
  format: (name: string, n: number) => string,
): string | null {
  const entry = buildChatList({
    agents: [{ id: agent.id, name: agent.name, status: "idle", last_task_activity_at: null, updated_at: "" }],
    groups: [],
    headRuns: [],
    approvals: [],
    recordChats: chats,
  }).find((e) => e.chatId === chatId);
  if (!entry) return null;
  return entry.ordinal ? format(entry.title, entry.ordinal) : entry.title;
}

const NO_EVENTS: UseChatStreamResult["events"] = [];
const NO_OUTPUTS: UseChatStreamResult["toolOutputs"] = {};
const NO_RESULTS: UseChatStreamResult["elicitationResults"] = {};
/** The record carries no live state frame. Read and quiet = ready; the
 *  "Sent" line covers the turn after a send (`awaitingResponse`). Never
 *  "unknown": nothing is wrong, there is just no probe for this chat. */
const RECORD_IDLE: StateEvent = { kind: "state", status: "idle", prompt: null };
/** The record's session file says a turn runs (`turnState: "busy"`). Before
 *  29.11.2026 the record view always claimed "ready": a message sent into
 *  the running turn then read "Sent…" for as long as the agent wrote no new
 *  row, and its echo was accused "unconfirmed" while the agent held it. */
const RECORD_WORKING: StateEvent = { kind: "state", status: "working", prompt: null };

export type RecordChatResult = UseChatStreamResult & {
  /** The record is off (404 `chat_record_disabled`) — show the agent's own chat. */
  disabled: boolean;
  /** The chat is not there (any other 404) — the caller drops `&chat=`. */
  missing: boolean;
  /** The chats of the record, for the header name (empty until loaded). */
  recordChats: RecordChat[];
  /** The model of this chat's pair as the record stores it (null until read). */
  chatModel: string | null;
  /** The chat stands still: MC takes no message for it. */
  chatPaused?: boolean;
  /** When ``chatPaused`` was last read (ms, this browser's clock). */
  chatPausedAt?: number;
  /** Read the chat again now, not at the next poll. */
  readAgain?: () => void;
};

export function useRecordChat(chatId: string | null, active = true, options: RecordChatOptions = {}): RecordChatResult {
  const sessionId = chatId ? options.sessionId ?? null : null;
  const around = options.around ?? null;
  // What is read: the chat, or one earlier session of it — a change of
  // either starts from nothing.
  const readKey = chatId && sessionId ? `${chatId}#${sessionId}` : chatId;
  // Lazy on purpose: without a chat id nothing of the reducer is touched —
  // the agent's own chat must not depend on this hook at all.
  const [chatState, dispatch] = useReducer(
    (state: ChatReducerState | null, event: ChatEvent) => chatReducer(state ?? createInitialChatState(), event),
    chatId,
    (id: string | null) => (id ? createInitialChatState() : null),
  );
  const [loading, setLoading] = useState(chatId != null);
  const [error, setError] = useState<Error | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [echoes, setEchoesState] = useState<PendingEcho[]>([]);
  // Mirror of `echoes` for `apply`, which must decide synchronously whether a
  // row matched a send (the seed read only counts rows after a matched line).
  const echoesRef = useRef<PendingEcho[]>([]);
  const setEchoes = useCallback((update: (prev: PendingEcho[]) => PendingEcho[]) => {
    const next = update(echoesRef.current);
    if (next === echoesRef.current) return;
    echoesRef.current = next;
    setEchoesState(next);
  }, []);
  const [awaiting, setAwaiting] = useState(false);
  const [chatModel, setChatModel] = useState<string | null>(null);
  const [chatPaused, setChatPaused] = useState(false);
  const [chatPausedAt, setChatPausedAt] = useState(0);
  const [turnBusy, setTurnBusy] = useState(false);
  // The turn's last sign of life as the record reported it (server clock).
  // A send remembers the value it saw; a busy turn whose stamp moved on
  // since then is alive after the send — no browser/server clock compare.
  const turnAtRef = useRef<string | null>(null);
  const turnAtAtSendRef = useRef<string | null | undefined>(undefined);
  // Bumped on every send: restarts the "Sent" ceiling.
  const [sendSeq, setSendSeq] = useState(0);
  const [recordChats, setRecordChats] = useState<RecordChat[]>([]);
  const [capabilities, setCapabilities] = useState<ChatCapabilities | null>(null);
  // Every row shown, by event id, with its payload as last dispatched.
  const seen = useRef<Map<string, string>>(new Map());
  const seeded = useRef(false);
  // A live preview / tool output is on screen (from the stream).
  const liveShown = useRef(false);
  // The record's previous read said the turn ended.
  const idleBefore = useRef(false);

  // A new chat id starts from nothing (the sessions page remounts ChatView
  // on a chat change; this keeps the hook honest on its own too).
  const prevChat = useRef<string | null>(readKey);
  if (prevChat.current !== readKey) {
    prevChat.current = readKey;
    turnAtRef.current = null;
    turnAtAtSendRef.current = undefined;
    seen.current = new Map();
    seeded.current = false;
    liveShown.current = false;
    idleBefore.current = false;
    echoesRef.current = [];
    setCapabilities(null);
    // Loading from the first render on: a reader that waits for the rows
    // (the search jump) must not take "not loading, empty" for the answer.
    setLoading(readKey != null);
    dispatch({ kind: "session_changed" } as ChatEvent);
  }

  const apply = useCallback((page: RecordHistoryPage, full: boolean) => {
    if (page.chat) {
      setChatModel(page.chat.model && page.chat.model.trim() ? page.chat.model : null);
      setChatPaused(page.chat.paused === true);
      setChatPausedAt(Date.now());
      const busy = page.chat.turnState === "busy";
      setTurnBusy(busy);
      // The turn runs and was alive after the send: the agent took it — the
      // same as a state frame ending "Sent" in the agent's own chat.
      const at = page.chat.turnStateAt ?? null;
      turnAtRef.current = at;
      if (busy && turnAtAtSendRef.current !== undefined && at !== turnAtAtSendRef.current) {
        setAwaiting(false);
      }
    }
    const fresh: ChatEvent[] = [];
    for (const row of page.events ?? []) {
      if (!row?.event) continue;
      const payload = JSON.stringify(row.event);
      const before = seen.current.get(row.id);
      if (before === undefined) fresh.push(row.event);
      seen.current.set(row.id, payload);
      // A row already shown goes in again only when it CHANGED (a tool card
      // that got its result later: same key, fuller payload — the reducer
      // replaces it in place). An unchanged answer re-sent on every poll
      // would end the live answer of the NEXT turn each time (the reducer
      // clears the preview on an assistant message).
      if (before !== payload) dispatch(row.event);
    }
    if (page.chat) {
      // A turn that ended without an answer row (cancelled, refused, an
      // error card) must not leave its live answer standing. Ended on two
      // reads in a row: the record follower imports the final row about
      // once a second, so by then the answer itself has replaced the preview.
      const idle = page.chat.turnState === "idle";
      if (idle && idleBefore.current && liveShown.current) {
        liveShown.current = false;
        dispatch(RECORD_IDLE);
      }
      idleBefore.current = idle;
    }
    // Only the full read knows whether older history exists.
    if (full) setHasMore(!!page.hasMore);
    const wasSeeded = seeded.current;
    seeded.current = true;
    if (fresh.length === 0 || (!wasSeeded && echoesRef.current.length === 0)) return;

    // After the first read every new row is the live tail. The first read
    // itself is old conversation — except for a send made before it landed:
    // only a user line no older than that send may match it (no fallback
    // to the oldest echo), and only rows after such a match end "Sent".
    let next = echoesRef.current;
    let matched = wasSeeded;
    let answered = false;
    const oldestSend = next.reduce((min, e) => Math.min(min, e.sentAt), Infinity);
    for (const ev of fresh) {
      if (ev.kind === "message" && ev.role === "user") {
        if (!wasSeeded) {
          const at = tsMs(ev);
          if (at != null && at < oldestSend - SEED_MATCH_SKEW_MS) continue;
        }
        const after = reconcilePendingEchoes(next, ev.text, { allowOldestFallback: wasSeeded });
        if (after !== next) matched = true;
        next = after;
        continue;
      }
      // Any sign the agent took the turn ends "Sent" — the same rule as the
      // agent's own chat. A turn may end with only a tool or error card.
      if (matched && TURN_SIGNS.has(ev.kind)) answered = true;
    }
    if (next !== echoesRef.current) setEchoes(() => next);
    if (answered) setAwaiting(false);
  }, [setEchoes]);

  const read = useCallback(async (tail = false) => {
    if (!chatId) return;
    if (sessionId) {
      // An earlier session does not change: one read, no tail polls.
      if (tail) return;
      try {
        const page = await fetchSessionHistory(chatId, sessionId, around);
        if (prevChat.current !== readKey) return;
        setError(null);
        apply(page, true);
      } catch (err) {
        if (prevChat.current !== readKey) return;
        setError(err instanceof Error ? err : new Error(String(err)));
      } finally {
        if (prevChat.current === readKey) setLoading(false);
      }
      return;
    }
    try {
      let full = !tail || !seeded.current;
      let page = await fetchRecordHistory(chatId, full ? RECORD_CHAT_PAGE : RECORD_CHAT_POLL_PAGE);
      if (prevChat.current !== readKey) return;
      const rows = page.events ?? [];
      if (!full && page.hasMore && rows.length > 0 && rows.every((r) => !seen.current.has(r.id))) {
        // More arrived since the last read than one poll page holds.
        full = true;
        page = await fetchRecordHistory(chatId, RECORD_CHAT_PAGE);
        if (prevChat.current !== readKey) return;
      }
      setError(null);
      apply(page, full);
    } catch (err) {
      if (prevChat.current !== readKey) return;
      setError(err instanceof Error ? err : new Error(String(err)));
    } finally {
      if (prevChat.current === readKey) setLoading(false);
    }
  }, [chatId, apply, sessionId, around, readKey]);

  // First read, and the record's chat list once for the header name.
  useEffect(() => {
    if (!chatId) return;
    setLoading(true);
    void read();
    let gone = false;
    request<{ chats: RecordChat[] }>("/api/v1/chat-record/chats")
      .then((res) => {
        if (!gone && Array.isArray(res?.chats)) setRecordChats(res.chats);
      })
      .catch(() => {});
    return () => {
      gone = true;
    };
  }, [chatId, read]);

  // The effort chip: this chat's own levels, from its agent. Not for an
  // earlier session (read only). A refusal or an older backend leaves it
  // null — no chip, never one guessed from the agent's own chat.
  const ownerId = chatId && !sessionId ? recordChats.find((c) => c.id === chatId)?.legacyAgentId ?? null : null;
  useEffect(() => {
    if (!chatId || !ownerId || turnBusy) return;
    let gone = false;
    fetchChatEffort(ownerId, chatId)
      .then((caps) => {
        if (!gone && caps && typeof caps === "object") setCapabilities(caps);
      })
      .catch(() => {});
    return () => {
      gone = true;
    };
  }, [chatId, ownerId, turnBusy]);

  const disabled = chatId != null && isRecordOff(error);
  const missing = chatId != null && isChatMissing(error);

  // The answer being written, live — the same `preview` / `tool_output`
  // events and the same reducer as the agent's own chat (useChatStream).
  // Not for an earlier session (read only) and not before the first read:
  // until then the reducer cannot tell whether the answer is already in.
  const liveUrl = chatId && !sessionId ? sseUrls.recordChat(chatId) : "";
  const onLive = useCallback((name: string, data: Record<string, unknown>) => {
    if (name !== "chat_event" || !seeded.current) return;
    const ev = data as unknown as ChatEvent;
    if (ev.kind !== "preview" && ev.kind !== "tool_output") return;
    liveShown.current = true;
    dispatch(ev);
    // The agent took the turn — the same sign that ends "Sent" in the
    // agent's own chat.
    setAwaiting(false);
  }, []);
  useSSE(liveUrl, { enabled: !!liveUrl && active && !disabled && !missing, onEvent: onLive });
  const echoesInFlight = echoes.some(inFlight);
  const readAgain = useCallback(() => {
    void read(true);
  }, [read]);
  const pollMs = awaiting || echoesInFlight ? RECORD_CHAT_FAST_POLL_MS : RECORD_CHAT_POLL_MS;
  useEffect(() => {
    if (!chatId || !active || disabled || missing || sessionId) return;
    const id = setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void read(true);
    }, pollMs);
    return () => clearInterval(id);
  }, [chatId, active, disabled, missing, pollMs, read, sessionId]);

  // Echoes the record does not confirm in time say so — the same clock as
  // the agent's own chat: while the record says the turn runs, a line sent
  // into it is queued (the daemon holds it behind the running reply) and no
  // clock runs; once the turn ends the clock restarts.
  const echoesPending = echoes.some((e) => e.status === "pending" || e.status === "queued");
  useEffect(() => {
    if (!echoesPending) return;
    const id = setInterval(() => setEchoes((prev) => markUnconfirmedEchoes(prev, Date.now(), turnBusy)), 1_000);
    return () => clearInterval(id);
  }, [echoesPending, setEchoes, turnBusy]);

  // "Sent" has a hard ceiling: with no state frame, a turn that writes
  // nothing (refused, cancelled, lost) would otherwise hold it for good.
  useEffect(() => {
    if (!awaiting) return;
    const id = setTimeout(() => setAwaiting(false), RECORD_CHAT_AWAIT_CEILING_MS);
    return () => clearTimeout(id);
  }, [awaiting, sendSeq]);

  const echoSent = useCallback(
    (text: string, midTurn = false) => {
      const now = Date.now();
      turnAtAtSendRef.current = turnAtRef.current;
      setEchoes((prev) => [...prev, { id: `rec-${now}-${prev.length}`, text, sentAt: now, status: "pending", midTurn }]);
      // Into a running turn: the turn is already on screen as "working";
      // "Sent…" would cover it (sendAwaitsAnswer).
      setAwaiting(sendAwaitsAnswer(midTurn));
      setSendSeq((n) => n + 1);
    },
    [setEchoes],
  );
  const echoFailed = useCallback((text: string) => {
    setEchoes((prev) => withdrawPendingEcho(prev, text));
    setAwaiting(false);
  }, [setEchoes]);
  // The texts are needed NOW (to refill the composer), so the ref is read
  // synchronously — the same contract as the agent's own chat.
  const withdrawQueued = useCallback((): string[] => {
    const { remaining, taken } = takeQueuedEchoes(echoesRef.current);
    if (taken.length === 0) return taken;
    setEchoes(() => remaining);
    return taken;
  }, [setEchoes]);
  const echoAgentStarting = useCallback((text: string, retry: () => void) => {
    let retried = false;
    setEchoes((prev) => {
      const echo = [...prev].reverse().find((e) => e.text === text);
      retried = !!echo?.retried;
      return markEchoStarting(prev, text);
    });
    setTimeout(() => {
      if (retried) return;
      setEchoes((prev) => markEchoRetried(prev, text));
      retry();
    }, ECHO_RETRY_DELAY_MS);
  }, [setEchoes]);

  return {
    events: chatState?.events ?? NO_EVENTS,
    subagentRuns: [],
    state: loading ? null : turnBusy ? RECORD_WORKING : RECORD_IDLE,
    usage: null,
    session: null,
    hasMore,
    connected: !error,
    loading,
    error,
    capabilities,
    pendingEchoes: echoes,
    echoSent,
    echoFailed,
    echoAgentStarting,
    withdrawQueued,
    awaitingResponse: awaiting,
    preview: chatState?.preview ?? null,
    todos: chatState?.todos ?? null,
    toolOutputs: chatState?.toolOutputs ?? NO_OUTPUTS,
    elicitationResults: chatState?.elicitationResults ?? NO_RESULTS,
    mode: null,
    disabled,
    missing,
    recordChats,
    chatModel,
    chatPaused,
    chatPausedAt,
    readAgain,
  };
}
