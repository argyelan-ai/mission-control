/**
 * What the chat view shows, from the store and nothing else (ADR-117 §2.2,
 * §4.2): whether the agent works, when a chain folds and which message can be
 * tried again are all read from entries.
 */
import type { ElicitationResultEvent, MessageEvent, TodoEvent, ToolDiff } from "@/lib/chatTypes";
import { comparePosition, liveText, visibleEntries, type ChatStore, type Position } from "./store";
import { questionStep, toolStep, type Note, type Step } from "./steps";
import type { ChatEntry, ChatMessageEvent, ElicitationEvent, RequestEvent, SentAttachment, TurnEvent } from "./types";

export interface FileChange {
  path: string;
  diffs: ToolDiff[];
  /** `null` with more than one edit: the sum of edits is not the change. */
  stats: { additions: number; deletions: number } | null;
}

/** What waits for the operator. `form` = a question that can be answered here;
 *  other request types get their card in the next stage. */
export interface OpenRequest {
  key: string;
  type: RequestEvent["type"];
  form: ElicitationEvent | null;
}

export type SentStatus =
  | { kind: "sent" }
  /** Held back while another turn runs. */
  | { kind: "queued" }
  /** Accepted, nothing runs, the agent has not taken it yet. */
  | { kind: "starting" }
  | { kind: "lost" }
  /** The turn broke off. `detail` is an error code or the source's words. */
  | { kind: "broken"; detail: string | null; steps: number; attempt: number; newest: boolean }
  /** The turn ran to its end without a word. Trying again is a new message. */
  | { kind: "empty"; newest: boolean };

export interface MessageItem {
  type: "message";
  key: string;
  at: Position;
  messageId: string | null;
  text: string;
  attachments: SentAttachment[];
  status: SentStatus;
}

export interface TurnItem {
  type: "turn";
  key: string;
  at: Position;
  /** `null`: these steps belong to no known turn (a chat from before turns
   *  existed). They are shown open, without a claim about the turn. */
  turn: TurnEvent | null;
  steps: Step[];
  waiting: OpenRequest[];
  answers: AnswerPart[];
  files: FileChange[];
}
export interface AnswerPart {
  key: string;
  text: string;
  growing: boolean;
}

export interface NoteItem {
  type: "note";
  key: string;
  at: Position;
  event: Note;
}

export type TimelineItem = MessageItem | TurnItem | NoteItem;

export interface Timeline {
  items: TimelineItem[];
  running: TurnEvent | null;
  /** The running turn waits for the operator. */
  waiting: boolean;
  /** No turn runs, but this many helpers of the chat still work. */
  background: number;
  /** What a stop would stop: the running turn, the background work, or nothing. */
  work: string | null;
  /** The last stop could not be confirmed, and nothing has started since. */
  stopUnconfirmed: boolean;
  todo: TodoEvent | null;
  /** The loaded part begins inside a turn: load older entries. */
  cut: boolean;
  /** Ids of the operator's messages the server has. */
  messageIds: ReadonlySet<string>;
}

const BACKGROUND = "background";

/** Kinds that carry data for other places and are no line of the chat. */
const SILENT = new Set(["turn", "usage", "mode", "state", "todo", "elicitation_result", "notification", "session_changed", "preview", "tool_output"]);

/** Counted as "new" after a dead zone: what a reader sees as an entry. */
export const isReadable = (e: ChatEntry): boolean => !SILENT.has(e.event.kind);

/** Typed by the operator: no other origin is named. */
const isOperator = (ev: MessageEvent) => ev.role === "user" && !ev.source;

export function buildTimeline(s: ChatStore): Timeline {
  const entries = visibleEntries(s);
  const live = liveText(s, entries);

  const turns = new Map<string, TurnEvent>();
  const answered = new Map<string, ElicitationResultEvent>();
  const messageIds = new Set<string>();
  const newestTurnOf = new Map<string, TurnEvent>();
  let running: TurnEvent | null = null;
  let todo: { event: TodoEvent; turnId: string | null } | null = null;
  let newestMessage: string | null = null;
  for (const e of entries) {
    const ev = e.event;
    if (ev.kind === "turn") {
      turns.set(ev.turnId, ev);
      if (ev.messageId) newestTurnOf.set(ev.messageId, ev);
      if (ev.status === "running") running = ev;
    } else if (ev.kind === "elicitation_result") answered.set(ev.elicitationId, ev);
    else if (ev.kind === "todo") todo = { event: ev, turnId: e.turnId ?? null };
    else if (ev.kind === "message" && isOperator(ev)) {
      const id = (ev as ChatMessageEvent).messageId;
      if (id) messageIds.add(id);
      newestMessage = e.id;
    }
  }

  const background = running ? 0 : (s.state?.background?.running ?? 0);
  const alive = new Set(background ? s.state?.background?.toolUseIds : []);

  const items: TimelineItem[] = [];
  const turnItems = new Map<string, TurnItem>();
  let loose: TurnItem | null = null;
  let cut = false;

  const openTurn = (e: ChatEntry, turn: TurnEvent | null): TurnItem => {
    const item: TurnItem = { type: "turn", key: turn ? `turn:${turn.turnId}` : `loose:${e.id}`, at: { ts: e.ts, seq: e.seq }, turn, steps: [], waiting: [], answers: [], files: [] };
    items.push(item);
    return item;
  };
  const turnOf = (e: ChatEntry): TurnItem => {
    const id = e.turnId;
    if (!id) return (loose ??= openTurn(e, null));
    let item = turnItems.get(id);
    if (!item) {
      const turn = turns.get(id) ?? null;
      if (!turn && s.from) cut = true;
      turnItems.set(id, (item = openTurn(e, turn)));
    }
    return item;
  };
  /** A text followed by another step was said on the way: it joins the chain. */
  const addStep = (item: TurnItem, step: Step) => {
    for (const a of item.answers) item.steps.push({ key: a.key, ts: null, kind: "say", status: "done", text: a.text });
    item.answers = [];
    item.steps.push(step);
  };

  for (const e of entries) {
    const ev = e.event;
    if (ev.kind === "turn") {
      loose = null;
      if (!turnItems.has(ev.turnId)) turnItems.set(ev.turnId, openTurn(e, ev));
      continue;
    }
    if (SILENT.has(ev.kind)) continue;
    const at = { ts: e.ts, seq: e.seq };
    if (ev.kind === "message" && isOperator(ev)) {
      loose = null;
      const msg = ev as ChatMessageEvent;
      items.push({
        type: "message",
        key: e.id,
        at,
        messageId: msg.messageId ?? null,
        text: msg.text,
        attachments: msg.attachments ?? [],
        status: sentStatus(msg, newestTurnOf, running, newestMessage === e.id, entries),
      });
      continue;
    }
    if (ev.kind === "message" && ev.role === "assistant" && !ev.source) {
      if (ev.text.trim()) turnOf(e).answers.push({ key: e.id, text: ev.text, growing: false });
      continue;
    }
    if (ev.kind === "thinking") {
      if (ev.text.trim()) addStep(turnOf(e), { key: e.id, ts: e.ts, kind: "think", status: "done", text: ev.text });
      continue;
    }
    if (ev.kind === "tool") {
      const item = turnOf(e);
      const step = toolStep(e, ev, item.turn?.status === "running" || alive.has(ev.toolUseId ?? ""), ev.toolUseId ? s.outputs.get(ev.toolUseId)?.text : undefined);
      addStep(item, step);
      if (step.status === "done") addFiles(item, step.diffs);
      continue;
    }
    if (ev.kind === "elicitation") {
      const item = turnOf(e);
      const step = questionStep(e, ev, answered.get(ev.elicitationId) ?? null, item.turn?.status === "running");
      addStep(item, step);
      if (step.status === "waiting") item.waiting.push({ key: e.id, type: "question", form: ev });
      continue;
    }
    if (ev.kind === "request") {
      const item = turnOf(e);
      const open = ev.status === "open" && item.turn?.status === "running";
      addStep(item, { key: e.id, ts: e.ts, kind: "ask", status: open ? "waiting" : ev.status === "open" ? "open" : "done" });
      if (open) item.waiting.push({ key: e.id, type: ev.type, form: null });
      continue;
    }
    const note: Note = ev.kind === "message" || ev.kind === "command" ? ev : { kind: "unknown", name: String(ev.kind) };
    // Inside a turn it is part of what happened there, in its place.
    if (e.turnId) addStep(turnOf(e), { key: e.id, ts: e.ts, kind: "note", status: "done", note });
    else items.push({ type: "note", key: e.id, at, event: note });
  }

  if (running) {
    const item = turnItems.get(running.turnId);
    if (item) {
      if (live.thinking) addStep(item, { key: "live:thinking", ts: live.thinking.startedAt ?? live.thinking.ts, kind: "think", status: "running", text: live.thinking.text, growing: true });
      if (live.answer) item.answers.push({ key: "live:answer", text: live.answer.text, growing: true });
    }
  }

  const todoOpen = todo && todo.event.items.length > 0 && (todo.event.items.some((i) => i.status !== "completed") || (running !== null && todo.turnId === running.turnId));
  return {
    items: items.filter((i) => i.type !== "turn" || i.turn !== null || i.steps.length > 0 || i.answers.length > 0),
    running,
    waiting: running !== null && (turnItems.get(running.turnId)?.waiting.length ?? 0) > 0,
    background,
    work: running?.turnId ?? (background ? BACKGROUND : null),
    stopUnconfirmed: !running && s.state?.lastStop?.outcome === "incomplete",
    todo: todoOpen ? todo!.event : null,
    cut,
    messageIds,
  };
}

function addFiles(item: TurnItem, diffs: ToolDiff[] | undefined) {
  for (const d of diffs ?? []) {
    if (!d.path) continue;
    const held = item.files.find((f) => f.path === d.path);
    if (held) {
      held.diffs.push(d);
      held.stats = null;
    } else {
      // `write`: the content before is unknown, so the lines are no claim.
      item.files.push({ path: d.path, diffs: [d], stats: d.kind === "write" ? null : { additions: d.additions, deletions: d.deletions } });
    }
  }
}

/** Ends that are no trouble (`_DONE_REASONS` of the chat daemon). */
const FINE = new Set(["answered", "cancelled", "withdrawn"]);

function sentStatus(msg: ChatMessageEvent, turnOf: Map<string, TurnEvent>, running: TurnEvent | null, newest: boolean, entries: ChatEntry[]): SentStatus {
  const { state, reason, attempt = 1 } = msg.delivery ?? {};
  if (state === "lost") return { kind: "lost" };
  if (state === "queued") return { kind: running ? "queued" : "starting" };
  const turn = msg.messageId ? turnOf.get(msg.messageId) : undefined;
  if (turn?.status === "running") return { kind: "sent" };
  const code = state === "ended" ? (reason ?? null) : null;
  if (code === "empty_turn") return { kind: "empty", newest };
  if ((code && !FINE.has(code)) || turn?.reason === "error" || turn?.reason === "interrupted") {
    const steps = turn ? entries.filter((e) => e.turnId === turn.turnId && e.event.kind === "tool").length : 0;
    return { kind: "broken", detail: turn?.detail ?? code, steps, attempt, newest };
  }
  return { kind: "sent" };
}

/** Local messages stand where they were sent: after everything that was there. */
export function placeAfter<T extends { after: Position | null }>(items: TimelineItem[], local: T[]): (TimelineItem | T)[] {
  const out: (TimelineItem | T)[] = [];
  const rest = [...local];
  for (const item of items) {
    while (rest.length && (rest[0].after === null || comparePosition(item.at, rest[0].after) > 0)) out.push(rest.shift()!);
    out.push(item);
  }
  return [...out, ...rest];
}
