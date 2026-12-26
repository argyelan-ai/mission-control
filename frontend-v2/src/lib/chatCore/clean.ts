/**
 * What comes over the wire, made safe to show. The server checks the shapes
 * too, but one broken entry must never close a chat: a value of the wrong type
 * is left out, a word nobody knows becomes the nearest honest one, and an entry
 * that says nothing usable stands as "this version cannot show it".
 */
import type { ElicitationChoice, ElicitationProperty, ElicitationSchema } from "@/lib/chatTypes";
import type { ChatEntry, ChatPlace, ChatStateDoc, EntryEvent, FileDiff, Helper, Known, Origin, PlanEvent, QueuedMessage, RequestEvent, SentAttachment, ToolEvent, ToolKind, TurnEvent, Written } from "./types";
import type { PermissionChoice } from "@/lib/permission";

type Raw = Record<string, unknown>;
const isObject = (v: unknown): v is Raw => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" ? v : null);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const list = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const objects = (v: unknown): Raw[] => list(v).filter(isObject);
const strings = (v: unknown): string[] => list(v).filter((x): x is string => typeof x === "string");
const oneOf = <T extends string>(v: unknown, words: readonly T[], otherwise: T): T => (words.includes(v as T) ? (v as T) : otherwise);

const TOOL_STATUS = ["running", "done", "failed", "stopped", "unfinished"] as const;
const TOOL_KINDS = ["read", "edit", "delete", "move", "search", "execute", "think", "fetch", "other"] as const satisfies readonly ToolKind[];
const HELPER_STATUS = ["running", "done", "failed", "stopped", "interrupted"] as const satisfies readonly Helper["status"][];
const ORIGIN = ["operator", "task", "nudge", "handoff", "voice", "request", "other"] as const satisfies readonly Origin[];
const WRITTEN = ["mc", "place", "before", "none"] as const satisfies readonly Written[];
const recorded = (raw: Raw) => ({ record: WRITTEN.find((w) => w === raw.record) ?? null, differs: raw.differs === true, withdrawn: raw.withdrawn === true });
/** Without a record nobody knows, whatever it says of itself. */
export const whoOf = (raw: { record?: unknown; origin?: unknown }): Origin => (raw.record === "none" && raw.origin === "operator" ? "other" : oneOf(raw.origin, ORIGIN, "other"));
const PLAN_STATUS = ["pending", "in_progress", "completed"] as const;
const REQUEST_STATUS = ["open", "answered", "declined", "cancelled", "expired"] as const satisfies readonly RequestEvent["status"][];
const KNOWN = ["yes", "no", "unknown"] as const satisfies readonly Known[];

export const attachments = (v: unknown): SentAttachment[] =>
  objects(v).flatMap((a) => (str(a.id) && str(a.name) !== null ? [{ id: a.id as string, name: a.name as string, size: num(a.size), mime: str(a.mime) }] : []));

/** Text, also when it came as something else: nothing a tool said is hidden. */
const output = (v: unknown): string | null => (v == null ? null : typeof v === "string" ? v : (JSON.stringify(v, null, 2) ?? null));

function diff(d: Raw): FileDiff {
  const lines = Array.isArray(d.lines) ? objects(d.lines).filter((l) => str(l.text) !== null && ["hunk", "ctx", "add", "del"].includes(l.t as string)) : undefined;
  return { path: str(d.path), oldText: str(d.oldText), newText: str(d.newText), truncated: d.truncated === true, ...(lines ? { lines: lines as unknown as FileDiff["lines"] } : {}) };
}

function tool(ev: Raw): Omit<ToolEvent, "kind"> {
  const found = isObject(ev.found) ? { matches: num(ev.found.matches), files: num(ev.found.files) } : null;
  return {
    status: oneOf(ev.status, TOOL_STATUS, "unfinished"),
    tool_kind: oneOf(ev.tool_kind, TOOL_KINDS, "other"),
    call: str(ev.call),
    name: str(ev.name),
    title: str(ev.title),
    input: isObject(ev.input) ? ev.input : null,
    result: output(ev.result),
    exit_code: num(ev.exit_code),
    found,
    locations: strings(ev.locations),
    ended_at: str(ev.ended_at),
    diffs: Array.isArray(ev.diffs) ? objects(ev.diffs).map(diff) : null,
    images: objects(ev.images) as unknown as ToolEvent["images"],
    helpers: Array.isArray(ev.helpers) ? objects(ev.helpers).map((h) => ({ id: str(h.id), agent: str(h.agent), task: str(h.task), status: oneOf(h.status, HELPER_STATUS, "interrupted"), duration_ms: num(h.duration_ms) })) : null,
  };
}

const choices = (v: unknown): ElicitationChoice[] =>
  objects(v).flatMap((c) => (str(c.const) !== null ? [{ const: c.const as string, title: str(c.title) ?? (c.const as string), ...(str(c.description) ? { description: c.description as string } : {}), ...(str(c.code) ? { code: c.code as string } : {}) }] : []));

/** Of a permission. One without an id is no button: nobody knows what it would do. */
const buttons = (v: unknown): PermissionChoice[] =>
  objects(v).flatMap((c) => (str(c.id) ? [{ id: c.id as string, name: str(c.name) ?? "", kind: str(c.kind), lasts: c.lasts === true, covers: isObject(c.covers) ? { tool: str(c.covers.tool), until: str(c.covers.until) } : null }] : []));

/** `null` = nothing in it that could be answered. */
function schema(v: unknown): ElicitationSchema | null {
  if (!isObject(v) || !isObject(v.properties)) return null;
  const properties: Record<string, ElicitationProperty> = {};
  for (const [key, p] of Object.entries(v.properties)) {
    if (!isObject(p) || !["string", "boolean", "number", "integer", "array"].includes(p.type as string)) continue;
    properties[key] = {
      type: p.type,
      ...(str(p.title) ? { title: p.title } : {}),
      ...(str(p.description) ? { description: p.description } : {}),
      ...(Array.isArray(p.enum) ? { enum: strings(p.enum) } : {}),
      ...(Array.isArray(p.oneOf) ? { oneOf: choices(p.oneOf) } : {}),
      ...(isObject(p.items) ? { items: { anyOf: choices(p.items.anyOf) } } : {}),
      ...(["string", "boolean"].includes(typeof p.default) ? { default: p.default } : {}),
    } as ElicitationProperty;
  }
  if (!Object.keys(properties).length) return null;
  return { type: "object", properties, required: strings(v.required).filter((k) => k in properties) };
}

function cleaned(raw: unknown): EntryEvent {
  if (!isObject(raw)) return { kind: "other", was: "?" };
  const kind = str(raw.kind) ?? "?";
  const base = { ts: str(raw.ts), began: str(raw.began), replaced: str(raw.replaced) };
  const text = str(raw.text);
  switch (kind) {
    case "message":
      if (text === null || (raw.role !== "user" && raw.role !== "assistant")) break;
      // Said to come from somebody nobody knows: then it was not the operator.
      return { ...base, ...recorded(raw), kind, role: raw.role, text, ...(raw.role === "user" ? { origin: whoOf(raw) } : {}), message: str(raw.message), incomplete: raw.incomplete === true, attachments: attachments(raw.attachments) };
    case "thinking":
      if (text === null) break;
      return { ...base, kind, text };
    case "tool":
      return { ...base, kind, ...tool(raw) };
    case "plan":
      return { ...base, kind, items: objects(raw.items).flatMap((i): PlanEvent["items"] => (str(i.content) !== null ? [{ content: i.content as string, status: oneOf(i.status, PLAN_STATUS, "pending") }] : [])) };
    case "error":
    case "notice":
      return { ...base, kind, code: str(raw.code), text: text ?? "" };
    case "turn":
      if (raw.status !== "running" && raw.status !== "ended") break;
      return {
        ...base, kind, status: raw.status,
        trigger: raw.trigger === "harness" || raw.trigger === "message" ? raw.trigger : null,
        message: str(raw.message), attempt: num(raw.attempt),
        reason: (["completed", "cancelled", "error", "interrupted"] as const).find((r) => r === raw.reason) ?? null,
        code: str(raw.code), detail: str(raw.detail), ended_at: str(raw.ended_at),
        ...(raw.beginning === "unknown" ? { beginning: "unknown" as const } : {}),
      } satisfies TurnEvent;
    case "request":
      return { ...base, ...recorded(raw), kind, type: raw.type === "question" || raw.type === "permission" ? raw.type : null, status: oneOf(raw.status, REQUEST_STATUS, "expired"), message: str(raw.message) ?? undefined, schema: schema(raw.schema), plan_approval: raw.plan_approval === true, plan_title: str(raw.plan_title), plan_cut: raw.plan_cut === true, counted: raw.counted === true, title: str(raw.title), input: isObject(raw.input) ? raw.input : null, choices: buttons(raw.choices), cut: raw.cut !== undefined && raw.cut !== null && raw.cut !== false, answer: raw.answer, ended_at: str(raw.ended_at), fingerprint: str(raw.fingerprint), call: str(raw.call), undelivered: raw.undelivered === true, unproven: raw.question_unproven === true, reason: str(raw.reason) };
    case "compaction":
      return { ...base, kind, text, tokens_before: num(raw.tokens_before), tokens_after: num(raw.tokens_after) };
    case "gap":
      return { ...base, kind, reason: str(raw.reason), lost: num(raw.lost) };
    case "other":
      return { ...base, kind, was: str(raw.was) ?? "?", text };
  }
  return { ...base, kind: "other", was: kind };
}

const known = new WeakMap<object, EntryEvent>();
/** The same event gives the same object: what did not change is not redrawn. */
export function cleanEvent(event: unknown): EntryEvent {
  if (!isObject(event)) return cleaned(event);
  let clean = known.get(event);
  if (!clean) known.set(event, (clean = cleaned(event)));
  return clean;
}

const entries = new WeakMap<ChatEntry, ChatEntry>();
export function cleanEntry(e: ChatEntry): ChatEntry {
  let clean = entries.get(e);
  if (!clean) entries.set(e, (clean = { ...e, event: cleanEvent(e.event) }));
  return clean;
}

/** An entry without an id or a rev cannot be held. */
export const canHold = (e: unknown): e is ChatEntry => isObject(e) && typeof e.id === "string" && typeof e.key === "string" && typeof e.rev === "number" && typeof e.seq === "number" && isObject(e.event);

const confirmed = (v: unknown) => (isObject(v) ? { confirmed: str(v.confirmed), requested: str(v.requested) } : null);
/** The levels of the row the program calls its thinking level (ACP category `thought_level`). */
const levelsOf = (options: unknown) => {
  const row = objects(options).find((o) => o.category === "thought_level");
  return objects(row?.choices).flatMap((c) => (str(c.value) ? [{ value: c.value as string, name: str(c.name) ?? (c.value as string) }] : []));
};
const QUEUE_STATE = ["accepted", "queued", "starting", "handed_over", "lost"] as const satisfies readonly QueuedMessage["state"][];
const PLACE_STATE = ["new", "starting", "on", "paused", "off", "failed", "disabled", "gone"] as const satisfies readonly ChatPlace["state"][];

const place = (v: unknown): ChatPlace | null => {
  if (!isObject(v) || !PLACE_STATE.includes(str(v.state) as ChatPlace["state"])) return null;
  const since = isObject(v.installing) ? str(v.installing.since) : null;
  return {
    state: v.state as ChatPlace["state"],
    waiting: num(v.waiting) ?? 0,
    full: typeof v.full === "boolean" ? v.full : null,
    working: num(v.working),
    disk: v.disk === "low" || v.disk === "unknown" ? v.disk : null,
    github: v.github === true,
    renewedAt: str(v.renewedAt),
    installing: since === null ? null : { since },
  };
};

/** `null` = nothing usable: nothing is known. */
export function cleanState(raw: unknown): ChatStateDoc | null {
  if (!isObject(raw)) return null;
  const { background, lastStop, mode, context, record, capabilities, turn } = raw;
  return {
    rev: num(raw.rev) ?? 0,
    title: str(raw.title),
    harness: str(raw.harness),
    working: oneOf(raw.working, KNOWN, "unknown"),
    ...(raw.canStop === undefined ? {} : { canStop: oneOf(raw.canStop, KNOWN, "unknown") }),
    turn: isObject(turn) ? { status: str(turn.status) } : null,
    background: isObject(background) ? { running: num(background.running) ?? 0, steps: strings(background.steps) } : null,
    queue: objects(raw.queue).flatMap((q): QueuedMessage[] => [{ messageId: str(q.messageId), state: oneOf(q.state, QUEUE_STATE, "accepted"), reason: str(q.reason), origin: whoOf(q), record: recorded(q).record, at: str(q.at), text: str(q.text) ?? "", chars: num(q.chars), attachments: attachments(q.attachments) }]),
    heardAt: isObject(raw.adapter) ? str(raw.adapter.heardAt) : null,
    notOpen: isObject(raw.notOpen) ? { since: str(raw.notOpen.since), reason: str(raw.notOpen.reason), nextTry: str(raw.notOpen.nextTry) } : null,
    lastStop: isObject(lastStop) ? { turn: str(lastStop.turn), outcome: oneOf(lastStop.outcome, ["stopped", "incomplete", "unknown"] as const, "unknown"), at: str(lastStop.at) } : null,
    model: confirmed(raw.model),
    effort: isObject(raw.effort) ? { ...confirmed(raw.effort), levels: levelsOf(raw.options) } : null,
    mode: isObject(mode) ? { value: str(mode.value), options: objects(mode.options).flatMap((o) => (str(o.value) ? [{ value: o.value as string, name: str(o.name) ?? (o.value as string) }] : [])) } : null,
    settingsFrom: (["chat", "agent"] as const).find((w) => w === raw.settingsFrom) ?? null,
    context: isObject(context) ? { usedPct: num(context.usedPct), used: num(context.used), size: num(context.size), at: str(context.at) } : null,
    ...(typeof raw.canSend === "boolean" ? { canSend: raw.canSend } : {}),
    ...(raw.paused === true ? { paused: true } : {}),
    place: place(raw.place),
    record: isObject(record) ? { complete: record.complete !== false } : null,
    capabilities: isObject(capabilities)
      ? {
          cancel: (["yes", "turn-boundary", "no"] as const).find((w) => w === capabilities.cancel),
          queue: (["native", "adapter", "no"] as const).find((w) => w === capabilities.queue),
          messageIds: capabilities.messageIds === true,
          open: capabilities.open === true,
          attachmentLimits: isObject(capabilities.attachmentLimits) ? { bytes: num(capabilities.attachmentLimits.bytes), count: num(capabilities.attachmentLimits.count) } : null,
          ...(Array.isArray(capabilities.attachments) ? { attachments: strings(capabilities.attachments) } : {}),
        }
      : null,
  };
}
