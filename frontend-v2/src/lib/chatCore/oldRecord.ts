/**
 * Entries from before the journal, in the words of the new ones. The old
 * record keeps a different shape per kind (`backend/app/services/
 * transcript_chat.py`), always with a `uuid`, and knows no turns. Everything
 * else in `chatCore` knows the new words only; this file goes when no chat
 * holds old entries any more.
 */
import type { ChatEvent, ElicitationResultEvent, ToolEvent as OldTool } from "@/lib/chatTypes";
import { splitToolTitle, type ToolVerb } from "@/lib/toolTitle";
import type { ChatEntry, EntryEvent, ToolKind } from "./types";

const KIND: Record<ToolVerb, ToolKind> = { read: "read", write: "edit", edit: "edit", command: "execute", search: "search", web: "fetch", fetch: "fetch", agent: "other" };

const isOld = (e: ChatEntry): boolean => "uuid" in e.event;

/** Old entries translated; what is no line of the chat is left out. */
export function fromOldRecord(entries: ChatEntry[]): ChatEntry[] {
  if (!entries.some(isOld)) return entries;
  const answers = new Map<string, ElicitationResultEvent>();
  for (const e of entries) {
    const ev = e.event as unknown as ChatEvent;
    if (isOld(e) && ev.kind === "elicitation_result") answers.set(ev.elicitationId, ev);
  }
  return entries.flatMap((e) => {
    if (!isOld(e)) return [e];
    // A question depends on another entry, everything else only on itself.
    if (e.event.kind as string === "elicitation") return translated(e, answers);
    let done = known.get(e);
    if (!done) known.set(e, (done = translated(e, answers)));
    return done;
  });
}
const known = new WeakMap<ChatEntry, ChatEntry[]>();

function translated(e: ChatEntry, answers: Map<string, ElicitationResultEvent>): ChatEntry[] {
  let event: EntryEvent | null;
  try {
    event = translate(e.event as unknown as ChatEvent, answers);
  } catch {
    event = { kind: "other", was: String(e.event.kind) };
  }
  return event ? [{ ...e, event }] : [];
}

function translate(ev: ChatEvent, answers: Map<string, ElicitationResultEvent>): EntryEvent | null {
  switch (ev.kind) {
    case "message": {
      const from = ev.source?.kind;
      if (from === "error") return { kind: "error", code: ev.error?.code ?? null, text: ev.text };
      if (from || ev.role === "teammate") return { kind: "notice", code: ev.notice?.code ?? null, text: ev.text };
      return { kind: "message", role: ev.role, text: ev.text, origin: ev.role === "user" ? "operator" : undefined };
    }
    case "thinking":
      return { kind: "thinking", text: ev.text };
    case "tool":
      return tool(ev);
    case "todo":
      return { kind: "plan", items: ev.items };
    case "elicitation": {
      const answer = answers.get(ev.elicitationId);
      // No turn, so nothing can be open: an old card without an answer ran out.
      return { kind: "request", type: "question", status: answer?.status ?? "expired", message: ev.message, counted: ev.counted, schema: ev.schema, answer: answer?.content };
    }
    case "command":
      return { kind: "notice", text: ev.command };
    case "elicitation_result":
    case "usage":
    case "mode":
    case "state":
    case "notification":
    case "preview":
    case "tool_output":
    case "session_changed":
      return null;
    default:
      return { kind: "other", was: String((ev as { kind: string }).kind) };
  }
}

function tool(ev: OldTool): EntryEvent {
  const { verb } = splitToolTitle(ev.name, ev.title);
  return {
    kind: "tool",
    // The old record says "done" from the start; no result = nobody knows.
    status: ev.status === "error" ? "failed" : ev.result === null ? "unfinished" : "done",
    tool_kind: verb ? KIND[verb] : "other",
    name: ev.name,
    title: ev.title,
    result: ev.result,
    locations: ev.locations,
    diffs: ev.diffs?.map((d) => ({ path: d.path, lines: d.lines, truncated: d.truncated })),
    helpers: ev.helpers?.map((h) => ({ id: h.id, agent: h.agent, task: h.name, status: h.state === "working" ? "interrupted" : h.state, duration_ms: h.durationMs })),
  };
}
