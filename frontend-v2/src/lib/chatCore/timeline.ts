/**
 * What the chat view shows, from the store and nothing else (ADR-117 §2.2,
 * §4.2). Two sources that never mix: a chain folds by its turn entry; whether
 * anything works or can be stopped is the state document's word, and only
 * without a document the turn entries'.
 */
import { cleanEntry, cleanEvent } from "./clean";
import { fromOldRecord } from "./oldRecord";
import { comparePosition, visibleEntries, type ChatStore, type Position } from "./store";
import { requestStep, toolStep, type FileChange, type Note, type Step } from "./steps";
import type { ChatEntry, ChatStateDoc, Known, MessageEvent, PlanEvent, RequestEvent, SentAttachment, ToolEvent, TurnEvent, QueuedMessage } from "./types";

export type SentStatus =
  | { kind: "sent" }
  /** Held back while another turn runs. `down`: nothing runs, the agent's
   *  program is gone and has to start again first. */
  /** `held`: a stop came, nothing works, and it goes out with the next message. */
  | { kind: "queued"; down?: boolean; held?: /** Since when, by the server's clock. */ { since: string | null } }
  /** Argyelan has it; the agent has not been heard of since. */
  | { kind: "accepted" }
  /** Taken, its turn has not begun. */
  | { kind: "starting" }
  | { kind: "lost"; /** By a stop, before the agent had it. */ stopped?: boolean }
  /** The turn broke off; `code` says why, `detail` in the source's words. */
  | { kind: "broken"; code: string | null; detail: string | null; steps: number; attempt: number; newest: boolean; /** The agent did nothing with it: sending it once more does no work twice. */ untouched: boolean }
  /** The turn ran to its end without a word. Trying again is a new message. */
  | { kind: "empty"; newest: boolean };

/** Which entry of the record something is, and the harness's own name for it;
 *  `null` while it is no entry yet. */
export interface EntryRef {
  id: string | null;
  nativeRef: string | null;
}
const refOf = (e: ChatEntry & { growing?: boolean }): EntryRef => ({ id: e.growing ? null : e.id, nativeRef: e.nativeRef ?? null });

export interface MessageItem extends EntryRef {
  type: "message";
  key: string;
  at: Position;
  messageId: string | null;
  text: string;
  /** Only the beginning of the text is here (the queue carries previews). */
  cut?: boolean;
  attachments: SentAttachment[];
  /** The agent's own record has other words for it. */
  differs?: boolean;
  /** Taken back, and run all the same. */
  withdrawn?: boolean;
  status: SentStatus;
}

export interface OpenRequest {
  key: string;
  request: RequestEvent;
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
  waiting: OpenRequest[];
  answers: ({ key: string; text: string; growing: boolean } & EntryRef)[];
  files: FileChange[];
  /** It runs for the command `/compact`, and the summary is not there yet. */
  compacting?: boolean;
}

export interface NoteItem {
  type: "note";
  key: string;
  at: Position;
  note: Note;
  /** It waits its turn (a message that is not the operator's own). */
  waits?: { messageId: string | null; cut: boolean; state: "accepted" | "queued" | "starting" | "lost" };
}

export type TimelineItem = MessageItem | TurnItem | NoteItem;

export interface Timeline {
  items: TimelineItem[];
  /** Does anything of this chat work? `unknown`: something should, and nobody
   *  has heard of it. */
  working: Known;
  /** Nothing of this chat was read yet: `working` is unknown because of that. */
  unheard: boolean;
  /** When the oldest running turn began; `null` = no turn runs. */
  since: string | null;
  /** The running turn waits for the operator. */
  waiting: boolean;
  /** No turn runs, but so many helpers of the chat still work. */
  helpers: number;
  /** What Stop would end; `null` = nothing. Changes when that has ended. */
  work: string | null;
  /** The turn `since` belongs to is summarising the chat (`compacting`). */
  compacting: boolean;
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

/** A message there is no record of. It stands where a message would, not in the
 *  chain: it may well be the operator's own. */
const isUnrecorded = (e: ChatEntry) => e.event.kind === "notice" && e.event.code === "no_record";

/** Said to be the operator's. Not saying it means that nobody knows, and then it
 *  is not shown as theirs. */
const isOperator = (ev: MessageEvent) => ev.role === "user" && ev.origin === "operator";

/** What waits and is not the operator's own, with enough to ask for it. */
export const waitingOf = (i: TimelineItem) => (i.type === "note" && i.waits && i.note.kind === "message" ? { ...i.waits, text: i.note.text, from: i.note.origin ?? ("other" as const) } : null);

/** May this view open the chat? Only where the program confirms the ids of
 *  messages; every other chat keeps today's view. */
export const isForThisView = (state: ChatStateDoc | null): boolean => state?.capabilities?.messageIds === true;

/** Like the times of the entries, so both sort together. */
const placeOf = (ts: string): string => {
  const ms = Date.parse(ts);
  return Number.isNaN(ms) ? ts : new Date(ms).toISOString().replace("Z", "000+00:00");
};

type Shown = ChatEntry & { growing?: boolean };

/** The entries, with what is half written in its place: text under the key its
 *  entry will have, and a running step with its newest output. */
/** A step whose input the model is still writing. A word of the live stream
 *  alone: an entry that said so would not be believed. */
function writingOf(raw: unknown): ToolEvent | null {
  const e = raw as { kind?: unknown; status?: unknown; chars?: unknown; name?: unknown; input?: { path?: unknown } | null } | null;
  if (e?.kind !== "tool" || e.status !== "writing") return null;
  const path = typeof e.input?.path === "string" ? e.input.path : null;
  const event = cleanEvent({ ...e, status: "running", input: path ? { path } : null, tool_kind: path && (e.name === "write" || e.name === "edit") ? "edit" : "other" }) as ToolEvent;
  return { ...event, writing: typeof e.chars === "number" && e.chars > 0 ? Math.round(e.chars) : 0 };
}

function withLive(s: ChatStore, entries: ChatEntry[], runs: (turn: string | null) => boolean): Shown[] {
  if (!s.live.length) return entries;
  const held = new Set([...s.entries.values()].map((e) => e.key));
  const live = s.live.map((p) => ({ ...p, event: writingOf(p.event) ?? cleanEvent(p.event) }));
  const steps = new Map(live.flatMap((p) => (p.event.kind === "tool" ? [[p.key, p.event] as const] : [])));
  const shown: Shown[] = entries.map((e) => {
    const newer = e.event.kind === "tool" && e.event.status === "running" ? steps.get(e.key) : undefined;
    return newer ? { ...e, event: { ...(e.event as ToolEvent), result: newer.result ?? null } } : e;
  });
  for (const p of live) {
    // A late frame of a turn that is over: it is stored, or gone.
    const writes = p.event.kind === "tool" && p.event.writing !== undefined;
    if ((p.event.kind === "tool" && !writes) || held.has(p.key) || !runs(p.turn)) continue;
    shown.push({ id: p.key, key: p.key, rev: 0, seq: Number.MAX_SAFE_INTEGER, ts: placeOf(p.ts), turn: p.turn, event: p.event, growing: !writes });
  }
  return shown.sort(comparePosition);
}

/** A page can begin in the middle of a turn. That part has no header yet, so it
 *  waits for its page like everything older. `cut`: nothing else is there, the
 *  page before is needed at once. */
function wholeTurns(s: ChatStore): { stored: ChatEntry[]; cut: boolean } {
  const all = fromOldRecord(visibleEntries(s)).map(cleanEntry);
  const first = s.from ? all[0]?.turn : null;
  if (!first || all.some((e) => e.event.kind === "turn" && e.turn === first)) return { stored: all, cut: false };
  const rest = all.filter((e) => e.turn !== first);
  return rest.some((e) => e.event.kind === "turn") ? { stored: rest, cut: false } : { stored: all, cut: true };
}

/** One step per entry as long as nothing about it changed. */
const made = new WeakMap<object, { of: string; step: Step }>();
function once(ev: object, of: string, make: () => Step): Step {
  const held = made.get(ev);
  if (held?.of === of) return held.step;
  const step = make();
  made.set(ev, { of, step });
  return step;
}

const same = (a: object, b: object): boolean => {
  const [x, y] = [a as Record<string, unknown>, b as Record<string, unknown>];
  const keys = Object.keys(x);
  return keys.length === Object.keys(y).length && keys.every((k) => x[k] === y[k]);
};
const sameList = (a: readonly object[], b: readonly object[]): boolean => a.length === b.length && a.every((x, i) => x === b[i] || same(x, b[i]));

function sameItem(a: TimelineItem, b: TimelineItem): boolean {
  if (a.type !== b.type || a.at.ts !== b.at.ts || a.at.seq !== b.at.seq) return false;
  if (a.type === "note") return a.note === (b as NoteItem).note && !a.waits && !(b as NoteItem).waits;
  if (a.type === "message") {
    const o = b as MessageItem;
    return a.id === o.id && a.nativeRef === o.nativeRef && a.text === o.text && a.cut === o.cut && a.differs === o.differs && a.withdrawn === o.withdrawn && a.messageId === o.messageId && same(a.status, o.status) && sameList(a.attachments, o.attachments);
  }
  const o = b as TurnItem;
  // The files come from the steps: equal steps, equal files.
  return a.turn === o.turn && a.compacting === o.compacting && sameList(a.steps, o.steps) && sameList(a.waiting, o.waiting) && sameList(a.answers, o.answers);
}

/** The message is the command to summarise the chat: `/compact`, alone or with
 *  words after it. A message that only mentions it is none. Told by what the
 *  operator sent, never by which harness runs the chat. */
export const isCompactCommand = (text: string | undefined): boolean => /^\/compact(?:\s|$)/.test(text ?? "");

/** Something the agent did in a turn, whatever became of it. */
const isWork = (ev: ChatEntry["event"]): boolean =>
  ev.kind === "tool" || ev.kind === "thinking" || ev.kind === "plan" || ev.kind === "request" || (ev.kind === "message" && ev.role === "assistant");

/** `before`: the timeline shown until now. An item that did not change stays
 *  the same object, so a long chat draws only what moves. */
export function buildTimeline(s: ChatStore, before?: Timeline): Timeline {
  const { stored, cut } = wholeTurns(s);

  const turns = new Map<string, TurnEvent>();
  const running: TurnEvent[] = [];
  /** The newest turn of each message, and the turn that brought it. */
  const turnOfMessage = new Map<string, { id: string; turn: TurnEvent }>();
  const messages = new Map<string, ChatEntry>();
  const unrecorded = new Map<string, ChatEntry>();
  /** Messages that are not the operator's, by id: they stand before the turn
   *  they began, like the operator's, so that nobody has to unfold it. */
  const foreign = new Map<string, ChatEntry>();
  /** Every turn of a message, in their order: one for each attempt. */
  const attempts = new Map<string, ChatEntry[]>();
  /** The turns in which the agent did anything at all. */
  const worked = new Set<string>();
  /** The turns whose summary is there. */
  const compacted = new Set<string>();
  let plan: { event: PlanEvent; turn: string | null } | null = null;
  for (const e of stored) {
    const ev = e.event;
    if (e.turn && isWork(ev)) worked.add(e.turn);
    if (e.turn && ev.kind === "compaction") compacted.add(e.turn);
    if (ev.kind === "turn" && e.turn) {
      turns.set(e.turn, ev);
      if (ev.status === "running") running.push(ev);
      if (ev.message) {
        turnOfMessage.set(ev.message, { id: e.turn, turn: ev });
        attempts.set(ev.message, [...(attempts.get(ev.message) ?? []), e]);
      }
    } else if (ev.kind === "plan") plan = { event: ev, turn: e.turn };
    else if (isUnrecorded(e)) unrecorded.set(e.key, e);
    else if (ev.kind === "message" && isOperator(ev)) {
      messages.set(ev.message ?? e.key, e);
    } else if (ev.kind === "message" && ev.role === "user" && ev.message) foreign.set(ev.message, e);
  }
  const runs = (turn: string | null) => turn !== null && turns.get(turn)?.status === "running";
  const entries = withLive(s, stored, runs);
  const alive = new Set(s.state?.background?.steps);
  /** The calls that asked something: the request says it, never a tool's name. */
  const asking = new Set([...s.entries.values()].flatMap((e) => (e.event.kind === "request" && e.event.call ? [e.event.call] : [])));

  /** Nobody has heard of the program yet, and nothing of the chat runs: then a
   *  message waits for its start, not behind something the agent does. */
  const begins = s.state?.turn?.status === "unknown" && !running.length;
  /** The program does not start: then nothing is "starting", it waits for that. */
  const down = !!s.state?.notOpen;
  const waitsAs = (of: QueuedMessage["state"]) => (down && of !== "lost" && of !== "accepted" ? "queued" : of === "handed_over" || (of === "queued" && begins) ? "starting" : of);

  const held = !down && !begins && !running.length && s.state?.working === "no" && !!s.state.lastStop;
  const waitingAs = (q: QueuedMessage): SentStatus => {
    const state = waitsAs(q.state);
    return state === "lost" ? { kind: "lost", stopped: q.reason === "cancelled" } : state === "queued" ? { kind: "queued", down, ...(held ? { held: { since: [q.at, s.state?.lastStop?.at].filter((at) => !!at).sort().at(-1) ?? null } } : {}) } : { kind: state as "accepted" | "starting" };
  };

  // A message that was sent again stands where it is tried now. An attempt the
  // agent did nothing with says nothing any more then. What had begun to work
  // stays, and its message with it.
  const waits = new Set((s.state?.queue ?? []).flatMap((q) => (q.messageId ? [q.messageId] : [])));
  const over = new Set<string>();
  /** Of a message that moved: the attempt it stands at; `null` = it waits, behind everything. */
  const movedTo = new Map<string, ChatEntry | null>();
  for (const [message, tries] of attempts) {
    if (!messages.has(message)) continue;
    const waiting = waits.has(message) && turns.get(tries.at(-1)!.turn!)?.status === "ended";
    const gone = (waiting ? tries : tries.slice(0, -1)).filter((e) => !worked.has(e.turn!));
    if (!gone.length) continue;
    for (const e of gone) over.add(e.turn!);
    movedTo.set(message, tries.find((e) => !over.has(e.turn!)) ?? null);
  }
  const placeOf = (e: ChatEntry, message?: string | null): Position => {
    const to = message ? movedTo.get(message) : undefined;
    return to === undefined ? e : to ?? { ts: null, seq: Number.MAX_SAFE_INTEGER };
  };
  const newestMessage = [...messages].reduce<{ key: string; at: Position } | null>((last, [id, e]) => {
    const at = placeOf(e, id);
    return !last || comparePosition(at, last.at) > 0 ? { key: e.key, at } : last;
  }, null)?.key;

  const items: TimelineItem[] = [];
  const turnItems = new Map<string, TurnItem>();
  const placed = new Set<string>();
  let loose: TurnItem | null = null;

  /** The turn runs for the command `/compact`. */
  const forCompact = (turn: TurnEvent | null | undefined): boolean => {
    const asked = turn?.message ? messages.get(turn.message)?.event : undefined;
    return asked?.kind === "message" && isCompactCommand(asked.text);
  };
  const compactingNow = (id: string | null, turn: TurnEvent | null | undefined): boolean => !!id && turn?.status === "running" && !compacted.has(id) && forCompact(turn);
  const openTurn = (e: ChatEntry, turn: TurnEvent | null): TurnItem => {
    const item: TurnItem = { type: "turn", key: turn ? `turn:${e.turn}` : `loose:${e.key}`, at: { ts: e.ts, seq: e.seq }, turn, turnId: turn ? e.turn : null, steps: [], waiting: [], answers: [], files: [], ...(turn && compactingNow(e.turn, turn) ? { compacting: true } : {}) };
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
  const addMessage = (e: ChatEntry, ev: MessageEvent, waiting?: SentStatus) => {
    loose = null;
    placed.add(e.key);
    const place = waiting ? { ts: null, seq: items.length } : placeOf(e, ev.message);
    items.push({
      ...refOf(e),
      type: "message",
      key: e.key,
      at: { ts: place.ts, seq: place.seq },
      messageId: ev.message ?? null,
      text: ev.text,
      attachments: ev.attachments ?? [],
      differs: ev.differs,
      withdrawn: ev.withdrawn,
      status: waiting ?? statusOf(ev.message ? turnOfMessage.get(ev.message) : undefined, newestMessage === e.key, stored, worked),
    });
  };

  const addNote = (e: ChatEntry) => {
    loose = null;
    placed.add(e.key);
    items.push({ type: "note", key: e.key, at: { ts: e.ts, seq: e.seq }, note: e.event as Note });
  };

  for (const e of entries) {
    const ev = e.event;
    if (ev.kind === "message" && isOperator(ev)) {
      // One that moved comes with the attempt it stands at.
      if (!placed.has(e.key) && !(ev.message && movedTo.has(ev.message))) addMessage(e, ev);
      continue;
    }
    if (e.turn && over.has(e.turn)) continue;
    if (ev.kind === "turn") {
      loose = null;
      // The message stands a moment behind the turn it began: it comes first.
      const asked = ev.message ? messages.get(ev.message) : undefined;
      if (asked && !placed.has(asked.key)) addMessage(asked, asked.event as MessageEvent);
      const nameless = ev.message ? (unrecorded.get(`msg:${ev.message}`) ?? foreign.get(ev.message)) : undefined;
      if (nameless && !placed.has(nameless.key)) addNote(nameless);
      if (e.turn && !turnItems.has(e.turn)) turnItems.set(e.turn, openTurn(e, ev));
      continue;
    }
    if (ev.kind === "plan" || placed.has(e.key)) continue;
    if (isUnrecorded(e)) {
      addNote(e);
      continue;
    }
    if (ev.kind === "message" && ev.role === "assistant") {
      if (ev.text.trim()) itemOf(e).answers.push({ ...refOf(e), key: e.key, text: ev.text, growing: e.growing === true });
      continue;
    }
    if (ev.kind === "thinking") {
      if (ev.text.trim()) addStep(itemOf(e), { key: e.key, kind: "think", status: e.growing ? "running" : "done", began: ev.began ?? ev.ts ?? e.ts, text: ev.text, growing: e.growing });
      continue;
    }
    if (ev.kind === "tool") {
      // The question itself says what this call was.
      if (ev.call && asking.has(ev.call) && ev.status !== "failed") continue;
      const item = itemOf(e);
      const [on, works] = [runs(e.turn), alive.has(e.key)];
      const step = once(ev, `${on}${works}`, () => toolStep(e.key, ev, on, works));
      addStep(item, step);
      if (ev.status === "done") for (const d of step.diffs ?? []) addFile(item, d);
      continue;
    }
    if (ev.kind === "request") {
      const item = itemOf(e);
      const on = runs(e.turn);
      const step = once(ev, `${on}`, () => requestStep(e.key, ev, on));
      addStep(item, step);
      if (step.status === "waiting") item.waiting.push({ key: e.key, request: ev });
      continue;
    }
    // What was read along with the message: between it and the answer, also when
    // the chain is folded.
    if (ev.kind === "notice" && ev.code === "file_mention") {
      const at = e.turn ? items.findIndex((i) => i.type === "turn" && i.turnId === e.turn) : -1;
      items.splice(at < 0 ? items.length : at, 0, { type: "note", key: e.key, at: { ts: e.ts, seq: e.seq }, note: ev });
      continue;
    }
    // Inside a turn it is part of what happened there, in its place.
    if (e.turn) addStep(itemOf(e), { key: e.key, kind: "note", status: "done", began: null, note: ev });
    else items.push({ type: "note", key: e.key, at: { ts: e.ts, seq: e.seq }, note: ev });
  }

  // A `/compact` turn whose summary has recorded figures says them in one line of
  // its own; the harness's one sentence after it would say the same again. It is
  // not drawn (the record keeps it). Decided by turn, entry and place, never by
  // the sentence's words; without figures, or with more than it, it stays.
  for (const item of turnItems.values()) {
    const last = item.steps.at(-1)?.note;
    if (item.answers.length === 1 && last?.kind === "compaction" && last.tokens_before != null && last.tokens_after != null && forCompact(item.turn)) item.answers = [];
  }

  const messageIds = new Set([...messages.keys(), ...foreign.keys(), ...[...unrecorded.keys()].flatMap((k) => (k.startsWith("msg:") ? [k.slice(4)] : []))]);
  for (const [n, q] of (s.state?.queue ?? []).entries()) {
    const known = q.messageId && movedTo.get(q.messageId) === null ? messages.get(q.messageId) : undefined;
    if (known && !placed.has(known.key)) addMessage(known, known.event as MessageEvent, waitingAs(q));
    if (q.messageId && messageIds.has(q.messageId)) continue;
    if (q.origin !== "operator") {
      if (q.messageId) messageIds.add(q.messageId);
      items.push({ type: "note", key: `waiting:${q.messageId ?? n}`, at: { ts: null, seq: items.length }, note: { kind: "message", role: "user", text: q.text, origin: q.origin }, waits: { messageId: q.messageId, cut: (q.chars ?? 0) > q.text.length, state: waitsAs(q.state) } });
      continue;
    }
    if (q.messageId) messageIds.add(q.messageId);
    // It has no place yet: behind everything that has one.
    items.push({ id: null, nativeRef: null, type: "message", key: q.messageId ? `msg:${q.messageId}` : `waiting:${n}`, at: { ts: null, seq: items.length }, messageId: q.messageId, text: q.text, cut: (q.chars ?? 0) > q.text.length, attachments: q.attachments ?? [], status: waitingAs(q) });
  }

  const unheard = s.state?.turn?.status === "unknown";
  // A chat nothing was ever sent to: nobody was heard, and nobody should be.
  const untouched = unheard && !stored.length && !s.state?.queue?.length;
  const working: Known = !s.state ? (running.length ? "yes" : "no") : untouched ? "no" : unheard && s.state.working === "no" ? "unknown" : s.state.working;
  const canStop = untouched ? false : s.state ? (s.state.canStop ?? s.state.working) !== "no" : running.length > 0;
  const planTurn = plan?.turn ?? null;
  const planOpen = plan && plan.event.items.length > 0 && (plan.event.items.some((i) => i.status !== "completed") || runs(planTurn));
  const old = new Map(before?.items.map((i) => [i.key, i]));
  return {
    items: items.filter((i) => i.type !== "turn" || i.turn !== null || i.steps.length > 0 || i.answers.length > 0).map((i) => {
      const was = old.get(i.key);
      return was && sameItem(was, i) ? was : i;
    }),
    working,
    unheard: unheard && !untouched,
    since: running.length ? (running[0].began ?? running[0].ts ?? null) : null,
    compacting: running.length > 0 && compactingNow([...turns].find(([, t]) => t === running[0])?.[0] ?? null, running[0]),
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

function statusOf(of: { id: string; turn: TurnEvent } | undefined, newest: boolean, entries: ChatEntry[], worked: ReadonlySet<string>): SentStatus {
  const turn = of?.turn;
  if (!turn || turn.status === "running") return { kind: "sent" };
  if (turn.code === "empty_turn") return { kind: "empty", newest };
  // The operator stopped it; that nobody could confirm it is said elsewhere.
  if (turn.code === "stop_incomplete" || (turn.reason !== "error" && turn.reason !== "interrupted")) return { kind: "sent" };
  const steps = entries.filter((e) => e.turn === of!.id && e.event.kind === "tool").length;
  return { kind: "broken", code: turn.code ?? null, detail: turn.detail ?? null, steps, attempt: turn.attempt ?? 1, newest, untouched: !worked.has(of!.id) };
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
