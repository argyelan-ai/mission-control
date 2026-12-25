/**
 * The chat list's live line: which row says what its agent does right now.
 *
 * The server says it (`GET /chat-record/chats/live`, docs/specs/chat-entries.md
 * "The chat list's live line"); this file only joins the answer to the rows
 * and cleans the words. Pure: no React, no fetching — `useLiveSteps` loads.
 *
 * Nothing is made up here: a row that is not named gets no line, a chat that
 * works without a known step says "Works", a kind this app does not know says
 * the same. "Waiting for you" always wins and has no line.
 */
import { STEP_KIND, plain, type StepKind } from "@/lib/chatCore/steps";
import type { ToolKind } from "@/lib/chatCore/types";
import type { ChatListEntry } from "@/lib/chatList";
import { maskSecrets } from "@/lib/maskSecrets";

/** What the server calls a step. The tool kinds are the chain's own; the rest are no tools. */
export const LIVE_KINDS = ["read", "edit", "delete", "move", "search", "execute", "fetch", "other", "agent", "think", "say", "compact"] as const;
export type LiveKind = (typeof LIVE_KINDS)[number];

/** Kinds that name a file: the line says which one. */
export const FILE_KINDS: readonly LiveKind[] = ["read", "edit", "delete", "move"];

export type LiveChat = {
  chatId: string;
  agentId: string | null;
  /** The agent's own chat. */
  main: boolean;
  working: boolean;
  waiting: boolean;
  step: { kind: string; target: string | null } | null;
  /** Since when it waits for the operator (ISO); null while it works. */
  waitingSince?: string | null;
};

export type LiveStep = { kind: LiveKind; target: string | null };
/** `step: null` = it works, and no step is known. */
export type LiveLine = { step: LiveStep | null };

const isKind = (kind: unknown): kind is LiveKind => (LIVE_KINDS as readonly unknown[]).includes(kind);

/** The sign of a step is the one of the chain: the same list, not a second one. */
export function iconKindOf(kind: LiveKind): StepKind {
  if (kind === "compact") return "note";
  return kind === "think" || kind === "say" || kind === "agent" ? kind : STEP_KIND[kind as ToolKind] ?? "tool";
}

/** The file's name as the chain shows it (masked, hidden signs written out). */
export const targetText = (target: string): string => plain(maskSecrets(target));

function lineOf(chat: LiveChat): LiveLine {
  const step = chat.step;
  if (!step || !isKind(step.kind)) return { step: null };
  return { step: { kind: step.kind, target: FILE_KINDS.includes(step.kind) && step.target ? step.target : null } };
}

/**
 * Every live chat by its chat id, and the agents' own chats by their agent. A
 * row that names a chat (a chat of the core, the agent's own one included) is
 * joined by that id; a row of the old list that names none, by its agent.
 */
function indexLive(chats: readonly LiveChat[]) {
  const own = new Map<string, LiveChat>();
  const byChat = new Map<string, LiveChat>();
  for (const chat of chats) {
    if (chat.main && chat.agentId) own.set(chat.agentId, chat);
    byChat.set(chat.chatId, chat);
  }
  return { own, byChat };
}

/**
 * The rows that get a line, by their key. A row of the agent's own chat is
 * joined by the agent, a further chat by its chat id. A row that waits for the
 * operator, one whose agent is off, groups and heads get none.
 */
export function joinLive(
  entries: readonly Pick<ChatListEntry, "key" | "kind" | "id" | "chatId" | "state">[],
  chats: readonly LiveChat[] | null | undefined,
): Map<string, LiveLine> {
  const out = new Map<string, LiveLine>();
  if (!chats?.length) return out;
  const { own, byChat } = indexLive(chats);
  for (const entry of entries) {
    if (entry.kind !== "agent" || entry.state === "waiting" || entry.state === "off") continue;
    const chat = entry.chatId ? byChat.get(entry.chatId) : own.get(entry.id);
    if (chat && chat.working && !chat.waiting) out.set(entry.key, lineOf(chat));
  }
  return out;
}

export const sameLine = (a: LiveLine | undefined, b: LiveLine | undefined): boolean =>
  a === b || (!!a && !!b && a.step?.kind === b.step?.kind && a.step?.target === b.step?.target && (a.step === null) === (b.step === null));

/** `next`, but every line that did not change is the object it was: a row
 *  that did not change is not drawn again. */
export function stabilise(prev: ReadonlyMap<string, LiveLine>, next: Map<string, LiveLine>): Map<string, LiveLine> {
  if (prev.size === next.size && [...next].every(([key, line]) => sameLine(prev.get(key), line))) return prev as Map<string, LiveLine>;
  return new Map([...next].map(([key, line]) => [key, sameLine(prev.get(key), line) ? prev.get(key)! : line]));
}

/** How often to ask: calm while nothing works, quick while something does. */
export const LIVE_BUSY_MS = 2_000;
export const LIVE_QUIET_MS = 10_000;
export const liveMs = (chats: readonly LiveChat[] | null | undefined): number =>
  chats?.some((c) => c.working) ? LIVE_BUSY_MS : LIVE_QUIET_MS;

/**
 * The rows whose chat waits for the operator, by key, with since when (ISO
 * or null). Joined like `joinLive`: the agent's own chat by the agent, a
 * further chat by its id.
 */
export function waitingOf(
  entries: readonly Pick<ChatListEntry, "key" | "kind" | "id" | "chatId">[],
  chats: readonly LiveChat[] | null | undefined,
): Map<string, string | null> {
  const out = new Map<string, string | null>();
  if (!chats?.length) return out;
  const { own, byChat } = indexLive(chats.filter((c) => c.waiting));
  for (const entry of entries) {
    if (entry.kind !== "agent") continue;
    const chat = entry.chatId ? byChat.get(entry.chatId) : own.get(entry.id);
    if (chat) out.set(entry.key, chat.waitingSince ?? null);
  }
  return out;
}
