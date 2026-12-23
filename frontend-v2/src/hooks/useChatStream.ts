"use client";

import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { mergeSwitchEvents, useChatSwitch } from "./useChatSwitch";
import { useSSE } from "@/lib/sse";
import { isTimelineKind } from "@/extensionPoints/chatEvents";
import type {
  SubagentRun,
  ChatCapabilities,
  ChatEvent,
  ChatSession,
  ElicitationResultEvent,
  ModeEvent,
  PreviewEvent,
  StateEvent,
  TimelineChatEvent,
  TodoEvent,
  ToolEvent,
  ToolOutputEvent,
  UsageEvent,
} from "@/lib/chatTypes";

// ── Optimistic echo ──────────────────────────────────────────────────────────
//
// A sent message used to appear only once the tailer had polled the transcript
// (1s interval) and the CLI had written the line — so the operator's own words
// took over a second to show up, which is what the "doesn't feel snappy" complaint
// was about. The echo renders the bubble locally the instant it is sent and
// steps aside when the real transcript event lands.
//
// It is deliberately NOT pushed through `chatReducer`: that reducer is a pure
// projection of the transcript, and mixing a local guess into it would make
// "what the agent actually recorded" unanswerable.

/** How long an echo may stay unacknowledged before it says so. Generous on
 *  purpose — the floor is the tailer's 1s poll plus however long the CLI takes
 *  to flush the line. Only counted while the agent is NOT mid-turn; see
 *  `markUnconfirmedEchoes`. */
export const ECHO_CONFIRM_TIMEOUT_MS = 10_000;

/** Wait before the single automatic retry of a send the backend rejected with
 *  `agent_starting`. One retry, not a loop: if the agent still isn't up, that is
 *  news the operator should get, not something to paper over indefinitely. */
export const ECHO_RETRY_DELAY_MS = 10_000;

/**
 * `pending`     — sent, waiting for the transcript. The ordinary case.
 * `queued`      — sent while the agent was mid-turn. The CLI genuinely queues
 *                 the line and only writes it once the running turn ends, so
 *                 there is nothing wrong and nothing to warn about.
 * `starting`    — the backend said the agent is still coming up
 *                 (`agent_starting`); one automatic retry is scheduled.
 * `unconfirmed` — the timeout passed while the agent was idle AND the stream
 *                 healthy, so the message may never have reached the CLI.
 *                 Truthful, not a spinner.
 */
export type EchoStatus = "pending" | "queued" | "starting" | "unconfirmed";

export interface PendingEcho {
  /** Local id — never a transcript uuid, so it can't collide with one. */
  id: string;
  text: string;
  sentAt: number;
  status: EchoStatus;
  /** True once the single `agent_starting` retry has been used up. */
  retried?: boolean;
  /** Sent while the agent was already mid-turn — the only case the CLI
   *  actually holds the line. The message that STARTS a turn is never held,
   *  it is the reason the agent is working (operator finding 04.09.2026 on
   *  omp, which writes the transcript only at the end of the turn). */
  midTurn?: boolean;
}

/** Commands whose SUCCESS discards the session. By definition their confirmation
 *  cannot appear in the transcript: the CLI starts a new file, and the sent line
 *  never shows up in it. The session switch itself IS the proof here (operator
 *  finding 2026-08-19: after /clear on the lead agent, the chat showed
 *  "not confirmed, check the terminal" although /clear ran cleanly).
 *  Deliberately narrow: only commands whose purpose is the rollover.
 *  /compact is NOT included - it compacts within the same session.
 *  /new: for headless agents the chat daemon uses it to open a new
 *  ACP session (its own file) - the same proof. */
const SESSION_CLEARING_COMMANDS = ["/clear", "/new"];

export function isSessionClearingCommand(text: string): boolean {
  const first = text.trim().split(/\s+/)[0]?.toLowerCase() ?? "";
  return SESSION_CLEARING_COMMANDS.includes(first);
}

/** Retires echoes that a session rollover has just ANSWERED: exactly the
 *  session-clearing commands above. Everything else stays untouched - a
 *  rollover for another reason (recycler, CLI auto-compact) must not
 *  wrongly tick off an ordinary message as delivered (the
 *  rollover strictness from R14a is thereby preserved). */
export function retireEchoesAnsweredByRollover(echoes: PendingEcho[]): PendingEcho[] {
  const next = echoes.filter((e) => !isSessionClearingCommand(e.text));
  return next.length === echoes.length ? echoes : next;
}

/**
 * Whether a send shows "Sent…" until the agent shows a sign of the turn.
 * Only a send from rest does: a line sent into a running turn finds the
 * agent already working — the status says so, and the line waits as a
 * queued echo. "Sent…" outranks every state, so it would hide the working
 * agent until the next transcript row (operator finding 29.11.2026: omp
 * writes a thinking block only when it ends, "Sent…" stood for 40 s+).
 */
export function sendAwaitsAnswer(midTurn: boolean): boolean {
  return !midTurn;
}

/** Echo states that are simply waiting on something known and expected — no
 *  warning belongs on any of them. */
export function isCalmEchoStatus(status: EchoStatus): boolean {
  return status !== "unconfirmed";
}

/** Whitespace-insensitive compare: the CLI echoes back what it received, but a
 *  trailing newline or a re-wrapped paste must still count as the same message. */
function sameMessage(a: string, b: string): boolean {
  const norm = (s: string) => s.replace(/\s+/g, " ").trim();
  return norm(a) === norm(b);
}

/**
 * Retires the echo that an incoming transcript user-message corresponds to.
 *
 * Prefers a text match. Falls back to the OLDEST echo when nothing matches,
 * because the two failure modes are not symmetric: retiring an echo early only
 * removes a local copy while the real message is on screen anyway, whereas
 * keeping it would show the same message twice — visible, and it looks broken.
 * (The operator typing directly in the terminal is the case that hits the
 * fallback; losing a still-pending echo there is harmless.)
 *
 * Pure so the rule can be tested without React.
 */
export function reconcilePendingEchoes(
  echoes: PendingEcho[],
  incomingText: string,
  { allowOldestFallback = true }: { allowOldestFallback?: boolean } = {},
): PendingEcho[] {
  if (echoes.length === 0) return echoes;
  const matched = echoes.findIndex((e) => sameMessage(e.text, incomingText));
  if (matched >= 0) return echoes.filter((_, i) => i !== matched);
  // The fallback is only safe for a LIVE user event, which almost certainly is
  // our own send arriving reformatted. A bulk history scan is different: after a
  // session rollover the refetched page is full of unrelated user messages, and
  // falling back there would retire a still-queued echo against a stranger —
  // claiming a delivery that hasn't happened.
  if (!allowOldestFallback) return echoes;
  return echoes.slice(1);
}

/** Removes the newest echo with this text — a failed send is always the most
 *  recent one, and nothing was delivered, so the bubble must go. */
export function withdrawPendingEcho(echoes: PendingEcho[], text: string): PendingEcho[] {
  const reversedIdx = [...echoes].reverse().findIndex((e) => sameMessage(e.text, text));
  if (reversedIdx < 0) return echoes;
  const idx = echoes.length - 1 - reversedIdx;
  return echoes.filter((_, i) => i !== idx);
}

/**
 * Flips echoes that have gone unacknowledged past the timeout — but ONLY while
 * the agent is not mid-turn.
 *
 * This is the bug the operator hit: a message sent while the agent is working is
 * QUEUED by the CLI and reaches the transcript only after the running turn ends.
 * A turn can easily outlast ten seconds, so the timer declared "not
 * confirmed" at a message that was sitting safely in the queue. While the agent
 * works, echoes read `queued` instead and the clock does not run at all; it
 * resumes once the agent is idle, where an unacknowledged message really is
 * suspicious.
 *
 * `starting` is likewise never flipped: it has its own retry in flight.
 * Returns the same array when nothing changed, so callers can skip a re-render.
 */
export function markUnconfirmedEchoes(
  echoes: PendingEcho[],
  now: number,
  agentWorking = false,
): PendingEcho[] {
  let changed = false;
  const next = echoes.map((e) => {
    if (agentWorking) {
      // Mid-turn: show the queue, don't start a clock. Only a line sent INTO
      // the running turn is queued; the one that started it just waits.
      if (e.status === "pending" && e.midTurn) {
        changed = true;
        return { ...e, status: "queued" as const };
      }
      return e;
    }
    // Turn over: a queued line should now be written, so it goes back to
    // waiting-and-counting rather than staying "queued" forever. The clock
    // restarts HERE: counted from the original send it had long expired,
    // and the line was accused the very second the turn ended — before the
    // CLI had even had its usual few seconds to write it (operator finding
    // 03.09.2026).
    if (e.status === "queued") {
      changed = true;
      return { ...e, status: "pending" as const, sentAt: now };
    }
    if (e.status === "pending" && now - e.sentAt >= ECHO_CONFIRM_TIMEOUT_MS) {
      changed = true;
      return { ...e, status: "unconfirmed" as const };
    }
    return e;
  });
  return changed ? next : echoes;
}

/**
 * Takes every queued echo out of the list and hands their texts back, oldest
 * first. Backs the "Withdraw"/"Edit" buttons: the CLI's "Up" pulls
 * ALL queued messages into its input line at once (queue-operation popAll,
 * live 03.09.2026), so the local copies go together, and the texts go back
 * to the composer in the order they were queued. Returns the identical array
 * when nothing was queued, so callers can skip a re-render.
 */
export function takeQueuedEchoes(echoes: PendingEcho[]): { remaining: PendingEcho[]; taken: string[] } {
  const taken = echoes.filter((e) => e.status === "queued").map((e) => e.text);
  if (taken.length === 0) return { remaining: echoes, taken };
  return { remaining: echoes.filter((e) => e.status !== "queued"), taken };
}

/** Marks an echo as waiting on a starting agent and records that its one retry
 *  is still available. */
export function markEchoStarting(echoes: PendingEcho[], text: string): PendingEcho[] {
  const reversedIdx = [...echoes].reverse().findIndex((e) => sameMessage(e.text, text));
  if (reversedIdx < 0) return echoes;
  const idx = echoes.length - 1 - reversedIdx;
  const next = echoes.slice();
  next[idx] = { ...next[idx], status: "starting" };
  return next;
}

/** Records that the single automatic retry for this echo has been spent. */
export function markEchoRetried(echoes: PendingEcho[], text: string): PendingEcho[] {
  const reversedIdx = [...echoes].reverse().findIndex((e) => sameMessage(e.text, text));
  if (reversedIdx < 0) return echoes;
  const idx = echoes.length - 1 - reversedIdx;
  const next = echoes.slice();
  next[idx] = { ...next[idx], status: "pending", retried: true };
  return next;
}

// ── Reducer ──────────────────────────────────────────────────────────────────
//
// Pure — no I/O, no React. `useChatStream` below feeds it both the initial
// history page (one dispatch per event) and every live "chat_event" SSE
// frame; both paths go through the exact same reducer, so replaying history
// and tailing live traffic behave identically.

export const MAX_CHAT_EVENTS = 1500;

export interface ChatReducerState {
  events: TimelineChatEvent[];
  /** Dedup/replace lookup key -> index into `events`. See `eventKey` for why
   *  this isn't simply the event's `uuid`. */
  index: Map<string, number>;
  state: StateEvent | null;
  usage: UsageEvent | null;
  /** The look over the shoulder: what the CLI is currently writing to the screen
   *  before it is in the transcript. Its own slot, never part of the timeline -
   *  a preview replaces the previous one, the real reply supersedes it, and
   *  an idle agent has none (an orphan without a reply would be a
   *  lie). */
  preview: PreviewEvent | null;
  /** Bumped every time a `session_changed` event is processed. The hook
   *  watches this to know a history refetch is needed — it can't rely on
   *  `events` being empty as the signal, since a second rollover could land
   *  before the first refetch re-seeds anything. */
  sessionChangedAt: number;
  /** The agent's newest todo snapshot (TodoWrite / ACP plan, normalised by
   *  the backend). Its own slot, never the timeline: a snapshot replaces the
   *  one before it. */
  todos: TodoEvent | null;
  /** Live output of RUNNING tools, by `toolUseId` (ACP only so far). Its own
   *  slot like `preview`: the tool's result ends an entry, a resting agent or
   *  a new session clears all of them. Replaced as a whole object on every
   *  change, so consumers can select by identity. */
  toolOutputs: Record<string, ToolOutputEvent>;
  /** What became of each question card (chat package P3), by
   *  `elicitationId`. A side slot: the card in the timeline reads it to show
   *  "answered: X" / "no longer open" — also after a reload, since the
   *  result is a transcript line. */
  elicitationResults: Record<string, ElicitationResultEvent>;
  /** The newest session-mode change (plan mode on/off), or `null`. */
  mode: ModeEvent | null;
}

const NO_TOOL_OUTPUTS: Record<string, ToolOutputEvent> = {};
const NO_ELICITATION_RESULTS: Record<string, ElicitationResultEvent> = {};

export function createInitialChatState(): ChatReducerState {
  return {
    events: [], index: new Map(), state: null, usage: null, preview: null,
    sessionChangedAt: 0, todos: null, toolOutputs: NO_TOOL_OUTPUTS,
    elicitationResults: NO_ELICITATION_RESULTS, mode: null,
  };
}

/** A running thought (`preview.block === "thinking"`) ends when the model
 *  moves on — a tool call, the finished thought itself. An answer preview
 *  stays: only the answer ends it. */
function withoutThought(state: ChatReducerState): ChatReducerState {
  return state.preview?.block === "thinking" ? { ...state, preview: null } : state;
}

/** Milliseconds of an ISO timestamp, or `null` when it is missing or not
 *  readable. Instants, not strings: the writer stamps `…05.123Z`, the
 *  backend `…05.123456+00:00` — as strings those do not sort by time. */
function instant(ts: string | null | undefined): number | null {
  if (!ts) return null;
  const ms = Date.parse(ts);
  return Number.isNaN(ms) ? null : ms;
}

/** Is this preview already overtaken by the transcript? A snapshot of
 *  answer text is stale when it is not newer than the newest permanent
 *  assistant line; a running thought when it is not newer than the newest
 *  finished thought. Across kinds only an OLDER stamp is stale: the omp
 *  bridge stamps a finished thought and the first answer snapshot after it
 *  in the same call — the same millisecond, and the answer is still new.
 *
 *  Only bridge previews (`source: "acp"`) are checked. A pane preview
 *  (Claude Code) is cut off behind the last permanent line by the tailer
 *  itself (the pane anchor in `transcript_chat.py`), in the same loop that
 *  reads the transcript, and it carries the BACKEND clock while transcript
 *  lines carry the agent's — comparing those would drop live text whenever
 *  the agent's clock runs ahead.
 *
 *  A preview without a readable stamp is never called stale (worst case one
 *  line too many, never a missing running answer — as `seedSequence`).
 *  Scans from the end and stops at the first readable line of each kind. */
function overtakenByTranscript(events: TimelineChatEvent[], preview: PreviewEvent): boolean {
  if (preview.source === "pane") return false;
  const at = instant(preview.ts);
  if (at === null) return false;
  let answer: number | null = null;
  let thought: number | null = null;
  for (let i = events.length - 1; i >= 0 && (answer === null || thought === null); i--) {
    const ev = events[i];
    if (answer === null && ev.kind === "message" && ev.role === "assistant") answer = instant(ev.ts);
    else if (thought === null && ev.kind === "thinking") thought = instant(ev.ts);
  }
  const [same, other] = preview.block === "thinking" ? [thought, answer] : [answer, thought];
  return (same !== null && at <= same) || (other !== null && at < other);
}

/** The tool event this live output belongs to, if it is already known. */
function toolFor(state: ChatReducerState, toolUseId: string): ToolEvent | null {
  const i = state.index.get(`tool:${toolUseId}`);
  const ev = i === undefined ? undefined : state.events[i];
  return ev && ev.kind === "tool" ? ev : null;
}

function withoutToolOutput(state: ChatReducerState, toolUseId: string | null): ChatReducerState {
  if (!toolUseId || !(toolUseId in state.toolOutputs)) return state;
  const next = { ...state.toolOutputs };
  delete next[toolUseId];
  return { ...state, toolOutputs: next };
}

/**
 * Claude Code stamps every content block within one assistant turn with the
 * same top-level entry `uuid` — a turn with two `tool_use` blocks (parallel
 * tool calls) produces two ToolEvents that share that `uuid` but carry
 * distinct `toolUseId`s (see `transcript_chat.py`'s module docstring).
 * Deduping tool events on `uuid` alone would collapse the second call into
 * the first and silently drop it. `toolUseId` is the part that's actually
 * unique per tool call, and it stays stable when the live tailer republishes
 * the same event (mutated in place) once its `tool_result` lands — which is
 * exactly the "same uuid REPLACES" case this needs to resolve correctly.
 */
function eventKey(ev: TimelineChatEvent): string {
  if (ev.kind === "tool" && ev.toolUseId) return `tool:${ev.toolUseId}`;
  /* The KIND belongs in the key, not just the uuid: ONE transcript
     entry can carry SEVERAL blocks (thinking and reply in the same
     line), and all of them inherit the same entry uuid. Without the kind the
     reply counted as a duplicate of the thinking and was discarded.
     Measured live on an agent's omp transcript (2026-08-21): 10 of 25
     entries affected - the agent visibly thought in the chat and never
     said anything. Claude Code writes a separate line per block, so
     it went unnoticed until the first foreign adapter. */
  return `${ev.kind}:${ev.uuid}`;
}

function reindex(events: TimelineChatEvent[]): Map<string, number> {
  const index = new Map<string, number>();
  events.forEach((ev, i) => index.set(eventKey(ev), i));
  return index;
}

function pushOrReplace(state: ChatReducerState, ev: TimelineChatEvent): ChatReducerState {
  const key = eventKey(ev);
  const existingIndex = state.index.get(key);

  if (existingIndex !== undefined) {
    if (ev.kind !== "tool") {
      // Non-tool duplicate (Claude Code can repeat a line verbatim across a
      // resumed session) — ignored, first write wins.
      return state;
    }
    const events = state.events.slice();
    events[existingIndex] = ev;
    return { ...state, events };
  }

  let events = state.events.concat(ev);
  let index: Map<string, number>;
  if (events.length > MAX_CHAT_EVENTS) {
    events = events.slice(events.length - MAX_CHAT_EVENTS);
    index = reindex(events);
  } else {
    index = new Map(state.index);
    index.set(key, events.length - 1);
  }
  return { ...state, events, index };
}

/** States in which the CHAT itself runs no turn (a task turn of an ACP agent
 *  runs beside it, follow-up to ADR-097). */
const CHAT_AT_REST: ReadonlySet<StateEvent["status"]> = new Set(["idle", "task_working", "waiting_model"]);

export function chatReducer(state: ChatReducerState, event: ChatEvent): ChatReducerState {
  switch (event.kind) {
    case "state": {
      /* When the agent is idle there is nothing left to preview - whatever is
         still in the slot was never confirmed by the transcript. The CHAT is also idle
         while only a task is running or waiting for its model
         (ACP, review Z3): a chat turn stopped in that state must not
         remain shown as running. */
      const chatAtRest = CHAT_AT_REST.has(event.status);
      return {
        ...state,
        state: event,
        preview: chatAtRest ? null : state.preview,
        toolOutputs: chatAtRest ? NO_TOOL_OUTPUTS : state.toolOutputs,
      };
    }
    case "preview":
      /* The preview file and the transcript are two files with no
         common ordering, and the tailer reads the preview FIRST on each tick:
         a snapshot of text that just became a fixed line
         can arrive AFTER that line - and then stood as a second copy
         below it until the next preview (after a tool: minutes).
         Whatever is no newer than the newest fixed line of its kind (reply
         or finished thought) has been overtaken by the transcript (spec A PR-0,
         M6; same rule as `seedSequence` and the task block in the
         server). Bridge previews only - rules in `overtakenByTranscript`. */
      if (overtakenByTranscript(state.events, event)) return state;
      return { ...state, preview: event };
    case "tool_output": {
      /* The output file and the transcript are two files with no
         common ordering: a snapshot can arrive AFTER the result.
         A finished tool then gets no more live output -
         the result is the truth. */
      const owner = toolFor(state, event.toolUseId);
      if (owner && owner.result != null) return state;
      return { ...state, toolOutputs: { ...state.toolOutputs, [event.toolUseId]: event } };
    }
    case "usage":
      return { ...state, usage: event };
    case "todo":
      /* Newest wins. A history page can land AFTER a live snapshot (the two
         race at connect), so an older timestamp never replaces a newer one. */
      if (state.todos && event.ts < state.todos.ts) return state;
      return { ...state, todos: event };
    case "session_changed":
      /* The USAGE belonged to the old conversation and is cleared: after
         /clear the context ring would otherwise keep showing the old percentage
         until the agent next replied - for an idle
         agent, arbitrarily long. Showing nothing is right, a wrong value
         is not.

         The STATE stays: it describes the agent and its terminal, not
         the transcript. A rollover switches the file, not the agent -
         clearing it here would only produce a flicker after "status unclear". */
      return {
        ...state,
        events: [],
        index: new Map(),
        usage: null,
        preview: null,
        todos: null,
        toolOutputs: NO_TOOL_OUTPUTS,
        elicitationResults: NO_ELICITATION_RESULTS,
        mode: null,
        sessionChangedAt: state.sessionChangedAt + 1,
      };
    case "message":
      /* The agent's reply is what the preview announced -
         from here on it is in the transcript, so the preview has served its purpose. A
         line from the OPERATOR ends nothing: the agent keeps writing. */
      return pushOrReplace(
        event.role === "assistant" ? { ...state, preview: null } : state,
        event,
      );
    case "tool":
      /* Its result ends the live output (the card now shows
         the result itself). A tool call also ends a
         running thought: the model has finished thinking. */
      return pushOrReplace(
        withoutThought(event.result != null ? withoutToolOutput(state, event.toolUseId) : state),
        event,
      );
    case "thinking":
      /* The finished thought now lives in the history - the live line has
         served its purpose (otherwise it would show up twice). */
      return pushOrReplace(withoutThought(state), event);
    case "elicitation_result":
      /* First result wins: a question is answered once. A later line for the
         same card (an `expired` written by a restart after the answer) must
         not turn "answered" back into "no longer open". */
      if (state.elicitationResults[event.elicitationId]) return state;
      return {
        ...state,
        elicitationResults: { ...state.elicitationResults, [event.elicitationId]: event },
      };
    case "mode":
      if (state.mode && event.ts < state.mode.ts) return state;
      return { ...state, mode: event };
    default:
      /* Every other row kind (command, notification, question, card …) is
         a timeline row exactly when the `chat.event` registry has an entry
         for it (ADR-107 §3); anything else is dropped, as before. */
      return isTimelineKind(event.kind) ? pushOrReplace(state, event as TimelineChatEvent) : state;
  }
}

/**
 * The order in which history and already-arrived live events
 * go into the reducer.
 *
 * Both sources start at the same time: the history is an HTTP round trip,
 * the live stream an open connection. For a WORKING agent
 * the transcript is written every second - if a live line arrives
 * before the history is there, it sits alone in the list, and the history
 * is appended behind it afterwards. The reducer only appends and never sorts
 * (deliberately: transcript lines arrive in write order). Visible as
 * the newest line at the very TOP with the whole conversation below it - and
 * the jump to the end then lands on the oldest instead of the newest
 * message.
 *
 * So the hook collects live events as long as the history of the current
 * session has not been seeded yet, and only passes them on AFTERWARDS. That
 * is also correct when a line appears in both sources (the
 * tailer attaches at the end of the file when connecting, the history reads up to the
 * read time): the reducer discards duplicates by key.
 */
export function seedSequence(
  history: ChatEvent[],
  buffered: ChatEvent[],
): ChatEvent[] {
  /* Preview lines in the buffer are VOLATILE (replace-me slot): the previews/
     file survives the turn, and on open the buffer contained the whole
     last reply again - as a preview BELOW the finished message (which
     the history already carries as a message). That was exactly the operator's "double
     reply". Whatever lies before/next to the last assistant message has been
     confirmed or overtaken by the transcript: drop it. Only lines stamped AFTER the
     last reply can still be alive (the agent keeps writing). */
  let lastAssistantAt: number | null = null;
  for (let i = history.length - 1; i >= 0; i--) {
    const ev = history[i];
    if (ev.kind === "message" && ev.role === "assistant") {
      lastAssistantAt = instant(ev.ts);
      break;
    }
  }
  const stale = (ev: ChatEvent): boolean => {
    if (ev.kind !== "preview") return false;
    if (lastAssistantAt == null) return false;
    // Points in time, not strings: "...05.500Z" sorts as text BEFORE
    // "...05Z". Without a readable timestamp it cannot be recognised as stale -
    // keep it (the live slot replaces itself; at worst one
    // line too many, never a missing running reply).
    const at = instant((ev as { ts?: string | null }).ts);
    return at != null && at <= lastAssistantAt;
  };
  return [...history, ...buffered.filter((ev) => !stale(ev))];
}

/** Gap between "the CLI accepted the command" and "it applied it
 *  and wrote the file". Chosen generously: a second fetch that is too
 *  early costs only a round trip, one that is too late leaves the
 *  chip wrong for longer. */
const MODEL_SETTLE_MS = 2000;

/** A single empty list instead of a fresh `[]` per render - otherwise the
 *  identity changes on every pass and every `useMemo` depending on it
 *  recomputes for nothing. */
const EMPTY_RUNS: SubagentRun[] = [];

// ── Hook ─────────────────────────────────────────────────────────────────────

export interface UseChatStreamResult {
  events: TimelineChatEvent[];
  /** The subagent runs of THIS session - handshake value from the
   *  history fetch, not a live value (see `read_history` in the backend). Empty
   *  on older backends and for every harness without its own layout. */
  subagentRuns: SubagentRun[];
  state: StateEvent | null;
  usage: UsageEvent | null;
  session: ChatSession | null;
  hasMore: boolean;
  /** True once at least one frame (history load or live SSE event) has been
   *  observed since the last (re)connect attempt. There's no `onopen` signal
   *  wired into `useSSE` today, so this is an activity-based approximation,
   *  not a raw EventSource.readyState mirror. */
  connected: boolean;
  loading: boolean;
  error: Error | null;
  /** Server-derived harness capabilities (effort levels). `null` while history
   *  is still loading, or on a backend that predates the field. */
  capabilities: ChatCapabilities | null;
  /** The agent's own chat is paused (`ChatHistoryResponse.paused`). */
  paused?: boolean;
  /** When ``paused`` was last read (ms, this browser's clock). */
  pausedAt?: number;
  /** Read the history again now. */
  readAgain?: () => void;
  /** Locally-rendered messages awaiting their transcript confirmation, oldest
   *  first. Render these AFTER `events`. */
  pendingEchoes: PendingEcho[];
  /** Call the moment a send is dispatched — before the request resolves.
   *  `midTurn`: the agent was already working when this was sent. */
  echoSent: (text: string, midTurn?: boolean) => void;
  /** Call when that send failed: the echo is removed again, since nothing was
   *  delivered and a lingering bubble would claim otherwise. */
  echoFailed: (text: string) => void;
  /** Call on a 409 `agent_starting`: the echo waits calmly and the send is
   *  retried once via the supplied function. */
  echoAgentStarting: (text: string, retry: () => void) => void;
  /** Drops every QUEUED echo (the CLI still holds them) and hands their texts
   *  back so the caller can pop the terminal's queue (Up + C-u) and optionally
   *  put the text back into the composer. Echoes already on their way are
   *  untouched. Operator finding 03.09.2026: a queued steer could neither be
   *  withdrawn nor edited in the chat, only in the terminal. */
  withdrawQueued: () => string[];
  /** True from a send until the transcript shows any sign of life (a state
   *  change, a tool call, a message). Drives the honest "Sent…" line. */
  awaitingResponse: boolean;
  /** The live preview from the terminal while the agent is writing and the
   *  transcript does not yet carry the reply. Render AFTER `pendingEchoes`. */
  preview: PreviewEvent | null;
  /** The agent's newest todo snapshot, or `null` (none written yet, an older
   *  backend, or a fresh session). */
  todos: TodoEvent | null;
  /** Live output of running tools by `toolUseId` — see ChatReducerState. */
  toolOutputs: Record<string, ToolOutputEvent>;
  /** Fate of each question card by `elicitationId` (P3). */
  elicitationResults: Record<string, ElicitationResultEvent>;
  /** Newest live mode change (P3), or `null` — `capabilities.mode` is the
   *  value at history time. */
  mode: ModeEvent | null;
}

/**
 * Loads an agent's chat history (TanStack Query) and tails its live
 * transcript (`useSSE` on the `chat_event` channel), reducing both into one
 * timeline via `chatReducer`. A `session_changed` frame — live tail rolled
 * onto a new transcript file — clears the timeline and triggers a history
 * refetch so the new session's own history re-seeds it, rather than trying
 * to reconcile two unrelated transcripts' events.
 */
export function useChatStream(agentId: string | null, enabled = true): UseChatStreamResult {
  const [chatState, dispatch] = useReducer(chatReducer, undefined, createInitialChatState);
  const [connected, setConnected] = useState(false);
  const [pendingEchoes, setPendingEchoes] = useState<PendingEcho[]>([]);
  const [awaitingResponse, setAwaitingResponse] = useState(false);
  const echoSeqRef = useRef(0);
  /* Which session was seeded last - basis for detecting a
     session switch that the live stream missed. */
  const seededSessionIdRef = useRef<string | null>(null);
  /* WHEN seeding last happened. Previously the guard hinged on the
     session ID: a fresh reply with the SAME ID was discarded.
     But that is exactly the only gap filler when the stream was gone
     (iOS kills SSE in the background; the tailer keeps running with a continuing
     offset, the events of that time never reach the client).
     Visible as: lock the phone, unlock it, and the chat stays frozen
     at the old state forever. `pushOrReplace` is idempotent for known keys,
     so seeding again costs only work, never correctness. */
  const seededAtRef = useRef(0);
  const hasSeededRef = useRef(false);
  /* Live lines that arrive before the first history response - see
     `seedSequence`. */
  /* Preview lines now wait here too (calm initial build), hence
     wider than TimelineChatEvent. */
  const liveBufferRef = useRef<(TimelineChatEvent | PreviewEvent | ToolOutputEvent)[]>([]);
  /* Running retry timers (agent_starting), so that they die on leaving
     instead of sending to the previous agent. */
  const retryTimersRef = useRef<Set<number>>(new Set());

  useEffect(() => {
    const timers = retryTimersRef.current;
    return () => {
      timers.forEach((h) => window.clearTimeout(h));
      timers.clear();
    };
  }, []);

  const queryEnabled = enabled && !!agentId;

  /* This query carries the WHOLE conversation history - it must not be
     treated as a cheap list fetch. Without its own settings it inherited the
     global defaults (`providers.tsx`: staleTime 5 s, refetchOnWindowFocus
     true) and so reloaded on EVERY focus change, even when nothing
     had happened (measured 2026-09-18: 2 of 5 fetches were pure
     focus refetches with zero interaction).

     `staleTime: Infinity` is correct here and not merely frugal: every
     occasion that really needs fresh data has its OWN trigger -
     mount and agent switch (queryKey), `session_changed` (rollover),
     `/model` (capabilities), and the rebuild of the live stream
     (`onReconnect` below, the only case in which the backend swallowed events:
     the tailer attaches at the end of the file and replays nothing).

     Remember: a blanket `refetchOnWindowFocus: false` WITHOUT this
     reconnect refetch was once the bug - the transcript stayed on the old state
     permanently after "lock the phone, unlock it" (`seededAtRef`).
     The focus default is dropped here only because the reconnect replaces it
     precisely.

     `refetchOnMount: "always"` closes the gap that `staleTime: Infinity`
     would otherwise tear open: when leaving an agent its tailer
     is cleaned up (`TailerManager.release` cancels the task), and when coming back
     it is attached fresh at the END OF THE FILE (`acquire` sets the start to
     `path.stat().st_size`) - everything written in the meantime
     never arrives over the stream. The history is the only source for it.
     Without this reload a returned agent permanently showed its history from
     before the switch, although a whole conversation had run since
     (measurement 2026-09-18: step 7 of the harness stayed at 2 fetches). On the
     FIRST open this costs nothing - the cache is empty then, it stays at
     exactly one fetch. */
  const historyQuery = useQuery({
    queryKey: ["chat-history", agentId],
    queryFn: () => api.chat.history(agentId as string),
    enabled: queryEnabled,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnMount: "always",
  });
  const refetchHistory = historyQuery.refetch;
  const readHistoryAgain = useCallback(() => {
    void refetchHistory();
  }, [refetchHistory]);

  useEffect(() => {
    const data = historyQuery.data;
    if (!data) return;
    if (seededAtRef.current === historyQuery.dataUpdatedAt) return;
    seededAtRef.current = historyQuery.dataUpdatedAt;

    /* A session switch that the live stream did not notice (it was dead
       meanwhile - background tab, locked phone). Without this
       clearing, two unrelated conversations would stand one below the other without a separator, as if
       they were one. */
    if (hasSeededRef.current && seededSessionIdRef.current !== data.session.sessionId) {
      dispatch({ kind: "session_changed" });
    }
    seededSessionIdRef.current = data.session.sessionId;
    hasSeededRef.current = true;

    const buffered = liveBufferRef.current;
    liveBufferRef.current = [];
    for (const ev of seedSequence(data.events, buffered)) dispatch(ev);
    // The todo snapshot rides beside the page (newest of the whole file).
    if (data.todos) dispatch(data.todos);
  }, [historyQuery.data, historyQuery.dataUpdatedAt]);

  /* If the history fetch fails, the buffered live lines must not
     starve in the buffer - otherwise a wrong order would have become
     an empty chat. Better to show them unsorted than nothing at all. */
  useEffect(() => {
    if (!historyQuery.isError || hasSeededRef.current) return;
    hasSeededRef.current = true;
    const buffered = liveBufferRef.current;
    liveBufferRef.current = [];
    for (const ev of buffered) dispatch(ev);
  }, [historyQuery.isError]);

  const echoSent = useCallback((text: string, midTurn = false) => {
    echoSeqRef.current += 1;
    setPendingEchoes((prev) => [
      ...prev,
      { id: `echo-${echoSeqRef.current}`, text, sentAt: Date.now(), status: "pending", midTurn },
    ]);
    setAwaitingResponse(sendAwaitsAnswer(midTurn));
  }, []);

  const echoFailed = useCallback((text: string) => {
    setPendingEchoes((prev) => withdrawPendingEcho(prev, text));
    setAwaitingResponse(false);
  }, []);

  // Synchronous read of the current echoes for withdrawQueued: the caller needs
  // the texts NOW (to seed the composer), not after the next render.
  const pendingEchoesRef = useRef<PendingEcho[]>(pendingEchoes);
  pendingEchoesRef.current = pendingEchoes;
  const withdrawQueued = useCallback((): string[] => {
    const { remaining, taken } = takeQueuedEchoes(pendingEchoesRef.current);
    if (taken.length === 0) return taken;
    pendingEchoesRef.current = remaining;
    setPendingEchoes(remaining);
    return taken;
  }, []);

  /**
   * The backend refused because the agent is still booting. That is a wait, not
   * a failure: the echo says so calmly and the send is retried ONCE, after a
   * delay. One retry rather than a loop — if the agent still isn't up by then,
   * that is news the operator should get instead of an indefinitely spinning
   * bubble. `retry` is the caller's own send function, so the retry travels the
   * exact same path (including its error handling) as the original.
   */
  const echoAgentStarting = useCallback((text: string, retry: () => void) => {
    let alreadyRetried = false;
    setPendingEchoes((prev) => {
      const target = [...prev].reverse().find((e) => sameMessage(e.text, text));
      alreadyRetried = target?.retried === true;
      return alreadyRetried ? prev : markEchoStarting(prev, text);
    });
    if (alreadyRetried) return;
    /* The handle is remembered and cleared on leaving. Without that the
       timer kept running after an agent switch (ChatView is keyed on the agent ID,
       so it remounts) and 10 s later still sent to the
       PREVIOUS agent - with an error toast that has no visible connection. */
    const handle = window.setTimeout(() => {
      retryTimersRef.current.delete(handle);
      setPendingEchoes((prev) => markEchoRetried(prev, text));
      retry();
    }, ECHO_RETRY_DELAY_MS);
    retryTimersRef.current.add(handle);
  }, []);

  /** Retires the echo this transcript message corresponds to. Prefers a text
   *  match; falls back to the oldest echo, because a visible duplicate bubble is
   *  a worse failure than retiring one echo early (the real message is on screen
   *  either way — only the local copy disappears). */
  /** `fromHistory` = this text came from a bulk history page, not a live event,
   *  so no oldest-echo fallback (see reconcilePendingEchoes). */
  const reconcileEcho = useCallback((incomingText: string, fromHistory = false) => {
    setPendingEchoes((prev) =>
      reconcilePendingEchoes(prev, incomingText, { allowOldestFallback: !fromHistory }),
    );
  }, []);

  // Retire echoes that history brings in (a refetch after session rollover can
  // carry a message that was still pending locally).
  useEffect(() => {
    const data = historyQuery.data;
    if (!data) return;
    for (const ev of data.events) {
      if (ev.kind === "message" && ev.role === "user") reconcileEcho(ev.text, true);
      // A typed slash command comes back as `command`, not as a
      // message - so its echo was never cleared and after 10 s stood
      // permanently as "not confirmed". This also affects the model choice
      // in the dropdown: it sends `/model <name>` through the same path.
      if (ev.kind === "command") reconcileEcho(ev.command, true);
    }
  }, [historyQuery.data, reconcileEcho]);

  // Flip long-unacknowledged echoes rather than leaving them looking delivered —
  // but the clock only runs while the agent is NOT mid-turn (see
  // markUnconfirmedEchoes: the CLI queues messages sent during a turn, so a
  // timer running then accuses a message that is perfectly safe).
  // Only while the stream is healthy: on a dead stream we genuinely don't know,
  // and StatusLine already says the status is unclear.
  const agentWorking = chatState.state?.status === "working";
  useEffect(() => {
    if (pendingEchoes.length === 0 || !connected) return;
    const timer = setInterval(() => {
      const now = Date.now();
      setPendingEchoes((prev) => markUnconfirmedEchoes(prev, now, agentWorking));
    }, 1_000);
    return () => clearInterval(timer);
  }, [pendingEchoes.length, connected, agentWorking]);

  const streamUrl = agentId ? api.chat.streamUrl(agentId) : "";

  const onSSEEvent = useCallback(
    (eventName: string, data: Record<string, unknown>) => {
      /* The keepalive is the ONLY traffic on an idle agent.
         Without it `connected` stayed false until something happened by chance -
         and the status line claimed "status unclear" meanwhile. It carries
         no payload, so it does not touch the reducer. */
      if (eventName === "ping") { setConnected(true); return; }
      if (eventName !== "chat_event") return;
      setConnected(true);
      const ev = data as unknown as ChatEvent;
      /* Timeline lines wait as long as the history of the current session
         has not been seeded yet - otherwise the newest line would stand above
         the whole conversation (see `seedSequence`). State, usage and
         the session switch itself are not timeline lines and apply
         immediately: they order nothing, they replace a display slot. */
      const isTimeline =
        ev.kind === "message" || ev.kind === "tool" ||
        ev.kind === "thinking" || ev.kind === "command" ||
        ev.kind === "notification";
      /* Preview lines wait too: previews dispatched before the seed let
         the preview block grow and jump during the first layout, in addition to the
         timeline build (30 entries, then the rest) -
         the "flickers badly" on open (operator, 2026-09-14).
         After the seed, seedSequence decides which of them are still
         alive (the last reply is then already there as a message). */
      /* Live tool output waits likewise: only with the history does the
         reducer know whether its tool is already finished (then it is stale). */
      if ((isTimeline || ev.kind === "preview" || ev.kind === "tool_output") && !hasSeededRef.current) {
        liveBufferRef.current.push(ev);
      } else {
        dispatch(ev);
      }
      if (ev.kind === "message" && ev.role === "user") reconcileEcho(ev.text);
      if (ev.kind === "command") {
        reconcileEcho(ev.command);
        /* A model switch changes the agent's `settings.json` - and
           `capabilities.model` reads the chip value from exactly that.
           Without re-reading it kept showing the old model until something
           else happened to trigger a fetch; for an idle agent
           that means arbitrarily long (operator finding 2026-08-22).

           Read twice, not guessed: immediately, and once after a
           short while. The command is in the transcript as soon as the CLI has
           accepted the INPUT - it writes the file only when it APPLIES
           the switch. The second fetch covers this gap.
           Only what was read is ever displayed: if the CLI stays stuck
           for longer, the old value briefly shows - never an invented
           new one. */
        if (/^\/model\b/.test(ev.command)) {
          historyQuery.refetch();
          const handle = window.setTimeout(() => {
            retryTimersRef.current.delete(handle);
            historyQuery.refetch();
          }, MODEL_SETTLE_MS);
          retryTimersRef.current.add(handle);
        }
      }
      // A session switch answers exactly the commands that trigger it
      // (/clear) - their confirmation would otherwise never come, because the old transcript
      // is gone and the new one starts empty.
      if (ev.kind === "session_changed") {
        setPendingEchoes((prev) => retireEchoesAnsweredByRollover(prev));
      }
      // Any sign the agent processed the turn ends the "Sent…" line. A
      // `usage` frame alone doesn't count — it can arrive for the previous turn.
      if (
        ev.kind === "state" || ev.kind === "tool" || ev.kind === "thinking" ||
        ev.kind === "message" || ev.kind === "preview" || ev.kind === "tool_output"
      ) {
        setAwaitingResponse(false);
      }
      if (ev.kind === "session_changed") {
        // The new session has different history — force a re-seed once the
        // refetch resolves instead of trusting the (now stale) sessionId.
        seededSessionIdRef.current = null;
        hasSeededRef.current = false;
        liveBufferRef.current = [];
        historyQuery.refetch();
      }
    },
    [historyQuery, reconcileEcho],
  );

  const onSSEError = useCallback(() => setConnected(false), []);

  /* The only remaining reason to reload the history without the
     operator having done anything - and the only one that justifies it: when
     the stream is rebuilt the backend has already moved on. A
     fresh tailer attaches at the END OF THE FILE and replays nothing (see
     `acquire` in transcript_chat.py), a second client on the same file
     only gets the cached state. Everything that happened during the
     outage can only be recovered through the history. */
  const onSSEReconnect = useCallback(() => {
    historyQuery.refetch();
  }, [historyQuery]);

  useSSE(streamUrl, {
    enabled: queryEnabled && !!streamUrl,
    onEvent: onSSEEvent,
    onError: onSSEError,
    onReconnect: onSSEReconnect,
  });

  const chatSwitch = useChatSwitch(queryEnabled ? agentId : null);
  const switchChatId = chatSwitch.chat?.id ?? null;
  const events = useMemo(
    () => mergeSwitchEvents(chatState.events, chatSwitch.switches, switchChatId),
    [chatState.events, chatSwitch.switches, switchChatId],
  );

  return {
    events,
    subagentRuns: historyQuery.data?.subagentRuns ?? EMPTY_RUNS,
    state: chatState.state,
    usage: chatState.usage,
    session: historyQuery.data?.session ?? null,
    hasMore: historyQuery.data?.hasMore ?? false,
    connected,
    loading: historyQuery.isLoading,
    error: historyQuery.error as Error | null,
    capabilities: historyQuery.data?.capabilities ?? null,
    paused: historyQuery.data?.paused === true,
    pausedAt: historyQuery.dataUpdatedAt,
    readAgain: readHistoryAgain,
    pendingEchoes,
    echoSent,
    echoFailed,
    echoAgentStarting,
    withdrawQueued,
    awaitingResponse,
    preview: chatState.preview,
    todos: chatState.todos,
    toolOutputs: chatState.toolOutputs,
    elicitationResults: chatState.elicitationResults,
    mode: chatState.mode,
  };
}
