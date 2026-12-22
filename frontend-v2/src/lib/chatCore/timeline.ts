/**
 * What the chat view shows, from the store and nothing else (ADR-117 §2.2,
 * §4.2). Two sources that never mix: a chain folds by its turn entry; whether
 * anything works or can be stopped is the state document's word, and only
 * without a document the turn entries'.
 */
import { fromOldRecord } from "./oldRecord";
import { comparePosition, visibleEntries, type ChatStore, type Position } from "./store";
import { requestStep, toolStep, type FileChange, type Note, type Step } from "./steps";
import type { ChatEntry, Known, MessageEvent, PlanEvent, RequestEvent, SentAttachment, ToolEvent, TurnEvent } from "./types";

export type SentStatus =
  | { kind: "sent" }
  /** Held back while another turn runs. */
  | { kind: "queued" }
  /** Taken, its turn has not begun. */
  | { kind: "starting" }
  | { kind: "lost" }
  /** The turn broke off; `code` says why, `detail` in the source's words. */
  | { kind: "broken"; code: string | null; detail: string | null; steps: number; attempt: number; newest: boolean }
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
  turnId: string | null;
  steps: Step[];
  /** What waits for the operator. */
  waiting: { key: string; request: RequestEvent }[];
  answers: { key: string; text: string; growing: boolean }[];
  files: FileChange[];
}

export interface NoteItem {
  type: "note";
  key: string;
  at: Position;
  note: Note;
}

export type TimelineItem = MessageItem | TurnItem | NoteItem;

export interface Timeline {
  items: TimelineItem[];
  /** Does anything of this chat work? `unknown`: something should, and nobody
   *  has heard of it. */
  working: Known;
  /** When the oldest running turn began; `null` = no turn runs. */
  since: string | null;
  /** The running turn waits for the operator. */
  waiting: boolean;
  /** No turn runs, but so many helpers of the chat still work. */
  helpers: number;
  /** What Stop would end; `null` = nothing. Changes when that has ended. */
  work: string | null;
  /** The last stop could not be confirmed. */
  stopUnconfirmed: boolean;
  /** Something of this chat is missing, and no loaded entry says where. */
  incomplete: boolean;
  plan: PlanEvent | null;
  /** Only a part of one turn is loaded: load older entries. */
  cut: boolean;
  /** Ids of the operator's messages the server has, waiting ones too. */
  messageIds: ReadonlySet<string>;
}

/** Entries that are no line of the chat themselves. */
const SILENT = new Set(["turn", "plan"]);

/** Counted as "new" after a dead zone: what a reader sees as an entry. */
export const isReadable = (e: ChatEntry): boolean => !SILENT.has(e.event.kind);

/** Not said to come from somebody else than the operator. */
const isOperator = (ev: MessageEvent) => ev.role === "user" && (ev.origin ?? "operator") === "operator";

/** Like the times of the entries, so both sort together. */
const placeOf = (ts: string): string => {
  const ms = Date.parse(ts);
  return Number.isNaN(ms) ? ts : new Date(ms).toISOString().replace("Z", "000+00:00");
};

type Shown = ChatEntry & { growing?: boolean };

/** The entries, with what is half written in its place: text under the key its
 *  entry will have, and a running step with its newest output. */
function withLive(s: ChatStore, entries: ChatEntry[], runs: (turn: string | null) => boolean): Shown[] {
  if (!s.live.length) return entries;
  const held = new Set([...s.entries.values()].map((e) => e.key));
  const steps = new Map(s.live.flatMap((p) => (p.event.kind === "tool" ? [[p.key, p.event] as const] : [])));
  const shown: Shown[] = entries.map((e) => {
    const newer = e.event.kind === "tool" && e.event.status === "running" ? steps.get(e.key) : undefined;
    return newer ? { ...e, event: { ...(e.event as ToolEvent), result: newer.result ?? null } } : e;
  });
  for (const p of s.live) {
    // A late frame of a turn that is over: it is stored, or gone.
    if (p.event.kind === "tool" || held.has(p.key) || !runs(p.turn)) continue;
    shown.push({ id: p.key, key: p.key, rev: 0, seq: Number.MAX_SAFE_INTEGER, ts: placeOf(p.ts), turn: p.turn, event: p.event, growing: true });
  }
  return shown.sort(comparePosition);
}

/** A page can begin in the middle of a turn. That part has no header yet, so it
 *  waits for its page like everything older. `cut`: nothing else is there, the
 *  page before is needed at once. */
function wholeTurns(s: ChatStore): { stored: ChatEntry[]; cut: boolean } {
  const all = fromOldRecord(visibleEntries(s));
  const first = s.from ? all[0]?.turn : null;
  if (!first || all.some((e) => e.event.kind === "turn" && e.turn === first)) return { stored: all, cut: false };
  const rest = all.filter((e) => e.turn !== first);
  return rest.some((e) => e.event.kind === "turn") ? { stored: rest, cut: false } : { stored: all, cut: true };
}

export function buildTimeline(s: ChatStore): Timeline {
  const { stored, cut } = wholeTurns(s);

  const turns = new Map<string, TurnEvent>();
  const running: TurnEvent[] = [];
  /** The newest turn of each message, and the turn that brought it. */
  const turnOfMessage = new Map<string, { id: string; turn: TurnEvent }>();
  const messages = new Map<string, ChatEntry>();
  let newestMessage: string | null = null;
  let plan: { event: PlanEvent; turn: string | null } | null = null;
  for (const e of stored) {
    const ev = e.event;
    if (ev.kind === "turn" && e.turn) {
      turns.set(e.turn, ev);
      if (ev.status === "running") running.push(ev);
      if (ev.message) turnOfMessage.set(ev.message, { id: e.turn, turn: ev });
    } else if (ev.kind === "plan") plan = { event: ev, turn: e.turn };
    else if (ev.kind === "message" && isOperator(ev)) {
      if (ev.message) messages.set(ev.message, e);
      newestMessage = e.key;
    }
  }
  const runs = (turn: string | null) => turn !== null && turns.get(turn)?.status === "running";
  const entries = withLive(s, stored, runs);
  const alive = new Set(s.state?.background?.steps);

  const items: TimelineItem[] = [];
  const turnItems = new Map<string, TurnItem>();
  const placed = new Set<string>();
  let loose: TurnItem | null = null;

  const openTurn = (e: ChatEntry, turn: TurnEvent | null): TurnItem => {
    const item: TurnItem = { type: "turn", key: turn ? `turn:${e.turn}` : `loose:${e.key}`, at: { ts: e.ts, seq: e.seq }, turn, turnId: turn ? e.turn : null, steps: [], waiting: [], answers: [], files: [] };
    items.push(item);
    return item;
  };
  const itemOf = (e: ChatEntry): TurnItem => {
    if (!e.turn) return (loose ??= openTurn(e, null));
    let item = turnItems.get(e.turn);
    if (!item) {
      const turn = turns.get(e.turn) ?? null;
      turnItems.set(e.turn, (item = openTurn(e, turn)));
    }
    return item;
  };
  /** A text followed by another step was said on the way: it joins the chain. */
  const addStep = (item: TurnItem, step: Step) => {
    for (const a of item.answers) item.steps.push({ key: a.key, kind: "say", status: "done", began: null, text: a.text });
    item.answers = [];
    item.steps.push(step);
  };
  const addMessage = (e: ChatEntry, ev: MessageEvent) => {
    loose = null;
    placed.add(e.key);
    items.push({
      type: "message",
      key: e.key,
      at: { ts: e.ts, seq: e.seq },
      messageId: ev.message ?? null,
      text: ev.text,
      attachments: ev.attachments ?? [],
      status: statusOf(ev.message ? turnOfMessage.get(ev.message) : undefined, newestMessage === e.key, stored),
    });
  };

  for (const e of entries) {
    const ev = e.event;
    if (ev.kind === "turn") {
      loose = null;
      // The message stands a moment behind the turn it began: it comes first.
      const asked = ev.message ? messages.get(ev.message) : undefined;
      if (asked && !placed.has(asked.key)) addMessage(asked, asked.event as MessageEvent);
      if (e.turn && !turnItems.has(e.turn)) turnItems.set(e.turn, openTurn(e, ev));
      continue;
    }
    if (ev.kind === "plan" || placed.has(e.key)) continue;
    if (ev.kind === "message" && isOperator(ev)) {
      addMessage(e, ev);
      continue;
    }
    if (ev.kind === "message" && ev.role === "assistant") {
      if (ev.text.trim()) itemOf(e).answers.push({ key: e.key, text: ev.text, growing: e.growing === true });
      continue;
    }
    if (ev.kind === "thinking") {
      if (ev.text.trim()) addStep(itemOf(e), { key: e.key, kind: "think", status: e.growing ? "running" : "done", began: ev.began ?? ev.ts ?? e.ts, text: ev.text, growing: e.growing });
      continue;
    }
    if (ev.kind === "tool") {
      const item = itemOf(e);
      const step = toolStep(e.key, ev, runs(e.turn), alive.has(e.key));
      addStep(item, step);
      if (ev.status === "done") for (const d of ev.diffs ?? []) addFile(item, d);
      continue;
    }
    if (ev.kind === "request") {
      const item = itemOf(e);
      const step = requestStep(e.key, ev, runs(e.turn));
      addStep(item, step);
      if (step.status === "waiting") item.waiting.push({ key: e.key, request: ev });
      continue;
    }
    // Inside a turn it is part of what happened there, in its place.
    if (e.turn) addStep(itemOf(e), { key: e.key, kind: "note", status: "done", began: null, note: ev });
    else items.push({ type: "note", key: e.key, at: { ts: e.ts, seq: e.seq }, note: ev });
  }

  const messageIds = new Set(messages.keys());
  for (const q of s.state?.queue ?? []) {
    if (messageIds.has(q.messageId) || (q.origin ?? "operator") !== "operator") continue;
    messageIds.add(q.messageId);
    // It has no place yet: behind everything that has one.
    items.push({ type: "message", key: `msg:${q.messageId}`, at: { ts: null, seq: items.length }, messageId: q.messageId, text: q.text, attachments: q.attachments ?? [], status: { kind: q.state } });
  }

  const working: Known = s.state ? s.state.working : running.length ? "yes" : "no";
  const canStop = s.state ? (s.state.canStop ?? s.state.working) !== "no" : running.length > 0;
  const planTurn = plan?.turn ?? null;
  const planOpen = plan && plan.event.items.length > 0 && (plan.event.items.some((i) => i.status !== "completed") || runs(planTurn));
  return {
    items: items.filter((i) => i.type !== "turn" || i.turn !== null || i.steps.length > 0 || i.answers.length > 0),
    working,
    since: running.length ? (running[0].began ?? running[0].ts ?? null) : null,
    waiting: [...turnItems.values()].some((t) => t.waiting.length > 0),
    helpers: running.length ? 0 : (s.state?.background?.running ?? 0),
    work: canStop ? [...turns].flatMap(([id, t]) => (t.status === "running" ? [id] : [])).join(" ") || "background" : null,
    incomplete: s.state?.record?.complete === false && !stored.some((e) => e.event.kind === "gap"),
    stopUnconfirmed: s.state?.lastStop?.outcome === "incomplete",
    plan: planOpen ? plan!.event : null,
    cut,
    messageIds,
  };
}

function addFile(item: TurnItem, edit: NonNullable<ToolEvent["diffs"]>[number]) {
  if (!edit.path) return;
  const held = item.files.find((f) => f.path === edit.path);
  if (held) held.edits.push(edit);
  else item.files.push({ path: edit.path, edits: [edit] });
}

function statusOf(of: { id: string; turn: TurnEvent } | undefined, newest: boolean, entries: ChatEntry[]): SentStatus {
  const turn = of?.turn;
  if (!turn || turn.status === "running") return { kind: "sent" };
  if (turn.code === "empty_turn") return { kind: "empty", newest };
  // The operator stopped it; that nobody could confirm it is said elsewhere.
  if (turn.code === "stop_incomplete" || (turn.reason !== "error" && turn.reason !== "interrupted")) return { kind: "sent" };
  const steps = entries.filter((e) => e.turn === of!.id && e.event.kind === "tool").length;
  return { kind: "broken", code: turn.code ?? null, detail: turn.detail ?? null, steps, attempt: turn.attempt ?? 1, newest };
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
