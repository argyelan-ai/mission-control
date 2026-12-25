/**
 * The chat list of the new shell (ADR-102 "chat first", operator decision
 * 2026-11-18: variant C with the drawer from variant A).
 *
 * One list feeds both places it shows: the phone drawer (sidebar icon in the
 * chat header) and the always-visible left column on the desktop. Sections:
 *
 *   Waiting for you — a chat with an open approval, a group waiting at its
 *                     gate, a head that stopped with a question
 *   Today / Earlier — every other chat, newest first
 *
 * A chat is what MC has today: an agent session, an active group room, or a
 * head that waits on the operator. "Chats instead of fixed agents" (ADR-102
 * principle 2) changes the source later, not this shape.
 *
 * Pure: no React, no fetching — `components/layout/useChatList.ts` loads.
 */
import type { Agent, Approval } from "@/lib/types";
import type { RecordChat } from "@/lib/api";
import type { GroupSummary } from "@/lib/groupTypes";
import type { HeadRun } from "@/lib/heads";
import { openHeadQuestions } from "@/lib/inbox";
import { isAgentWorking } from "@/lib/agentStatus";
import { chatEntryHref, type ChatKind } from "@/lib/chatHistory";
import { openIn } from "@/lib/chatDoor";
import { modelDisplayName } from "@/lib/modelDisplayName";

/** waiting = the operator has to act · working = a turn runs · off = the
 *  agent's session is not running (not started, switched off, heartbeat
 *  gone) · idle = none of these. */
export type ChatListState = "waiting" | "working" | "off" | "idle";

/** What the session lists say about an agent's session beyond its status:
 *  host rows carry `session_running`, container rows `container_state`,
 *  both `last_seen_at` (heartbeat). Each is optional — a row without them
 *  makes no claim either way. */
export type SessionFacts = {
  session_running?: boolean;
  container_state?: string | null;
  last_seen_at?: string | null;
};

/** A heartbeat older than this means the session is gone — the same 90 s
 *  the backend uses for `session_running` and the comms directory's alive. */
export const SESSION_ALIVE_MS = 90_000;

/**
 * Is this agent's session not running (user test 21.11.2026: a switched-off
 * agent looked exactly like a running one in the picker)? True when the
 * host session is not running, the container is not running, or the last
 * heartbeat is missing or older than 90 s. A row that carries none of these
 * facts is not called off — nothing known, nothing claimed (K3).
 */
export function isAgentOff(agent: SessionFacts, now: Date = new Date()): boolean {
  if (agent.session_running === false) return true;
  if (agent.container_state != null && agent.container_state !== "running") return true;
  if (agent.last_seen_at === null) return true;
  if (typeof agent.last_seen_at === "string") {
    const seen = Date.parse(agent.last_seen_at);
    if (Number.isNaN(seen) || now.getTime() - seen > SESSION_ALIVE_MS) return true;
  }
  return false;
}

/** The full list's order (the phone's list screen and "All chats"):
 *  running agents first, those that are off below — each part keeps the
 *  order it came in. The shell's chat list stays newest first. */
export function runningFirst<T extends SessionFacts>(agents: readonly T[], now: Date = new Date()): T[] {
  const on = agents.filter((a) => !isAgentOff(a, now));
  const off = agents.filter((a) => isAgentOff(a, now));
  return [...on, ...off];
}

export type ChatListEntry = {
  key: string;
  kind: ChatKind;
  id: string;
  title: string;
  /** ISO time of the last thing that happened in this chat, if known. */
  at: string | null;
  state: ChatListState;
  href: string;
  /**
   * A further chat of an agent (chats slice S2, the record flag on): its
   * record id, and its number among the agent's chats (the agent row is
   * chat 1). The row names it "<agent> · chat <n>" while it carries no
   * title of its own.
   */
  chatId?: string;
  ordinal?: number;
  /** What runs the chat (record rows only): the model id the record names,
   *  the program's display name and the box. The row's second line. */
  model?: string | null;
  /** The catalogue's display name for the model, when it has one. */
  modelLabel?: string | null;
  harnessLabel?: string | null;
  boxName?: string | null;
  /** Since when it waits for the operator (ISO), when known. */
  waitingSince?: string | null;
};

export type ChatListSections = {
  waiting: ChatListEntry[];
  today: ChatListEntry[];
  earlier: ChatListEntry[];
};

export type ChatListInput = {
  agents: (Pick<
    Agent,
    "id" | "name" | "status" | "last_task_activity_at" | "last_chat_activity_at" | "updated_at"
  > &
    SessionFacts)[];
  groups: Pick<GroupSummary, "id" | "name" | "status" | "created_at" | "last_message">[];
  headRuns: HeadRun[];
  approvals: Pick<Approval, "agent_id" | "status">[];
  /** Chats of MC's chat record; empty while the record is off. */
  recordChats?: (Pick<
    RecordChat,
    "id" | "title" | "harness" | "legacyAgentId" | "agentDefault" | "archived" | "lastActivityAt" | "createdAt" | "core"
  > &
    Partial<Pick<RecordChat, "model" | "modelLabel" | "harnessLabel" | "boxName">>)[];
  /** The chat core runs: the list holds only chats of the core. An agent's
   *  one endless chat, further chats of today's kind, groups and heads are
   *  not rows then — they live under "Older chats". */
  coreOnly?: boolean;
};

/** The one harness whose chat daemon holds further chats (S2: omp over ACP
 *  in its container — the backend refuses a chat id for any other). */
const FURTHER_CHAT_HARNESS = "omp";

/** The later of two ISO times; null only when both are missing. */
function later(a: string | null | undefined, b: string | null | undefined): string | null {
  if (!a) return b ?? null;
  if (!b) return a;
  return Date.parse(a) >= Date.parse(b) ? a : b;
}

export function buildChatList(input: ChatListInput, now: Date = new Date()): ChatListEntry[] {
  const pending = new Set(input.approvals.filter((a) => a.status === "pending").map((a) => a.agent_id));
  const entries: ChatListEntry[] = [];
  // The agent row stands for its own chat: in the chat core it opens in the
  // new view, like any chat there (lib/chatDoor.ts).
  const ownChat = new Map(
    (input.recordChats ?? [])
      .filter((c) => c.agentDefault && c.legacyAgentId)
      .map((c) => [c.legacyAgentId as string, c] as const),
  );

  for (const agent of input.agents) {
    if (agent.status === "archived") continue;
    // With the core running an agent is never a row: its chats are (below).
    if (input.coreOnly) continue;
    entries.push({
      key: `agent:${agent.id}`,
      kind: "agent",
      id: agent.id,
      title: agent.name,
      // Server facts only, so every device sorts alike (operator pictures
      // 18.11.2026: a per-device "opened at" gave the desktop a Today
      // section the phone did not have). The chat's own time first — an
      // old task must not date a chat held today (user test 21.11.2026).
      at: agent.last_chat_activity_at ?? agent.last_task_activity_at ?? null,
      state: pending.has(agent.id)
        ? "waiting"
        : isAgentOff(agent, now)
          ? "off"
          : isAgentWorking(agent.status)
            ? "working"
            : "idle",
      href: openIn(ownChat.get(agent.id), chatEntryHref("agent", agent.id)),
    });
  }

  // Further chats of an agent (S2): one row each, next to the agent's own
  // row, numbered 2, 3, … by when they were created — never by the list's
  // order (the record sorts by activity, so writing in one chat would
  // renumber the others). The agent's default chat IS the agent row; an
  // archived chat, one of an agent not listed, or one of a harness whose
  // daemon holds no further chats (only omp does; a chat of the core is
  // listed whatever its harness) shows nothing.
  const listed = new Map(
    input.agents.filter((a) => a.status !== "archived").map((a) => [a.id, a] as const),
  );
  const further = (input.recordChats ?? []).filter(
    (c) =>
      (!c.agentDefault || input.coreOnly) &&
      !c.archived &&
      // A chat of the core is listed whatever its harness: the core said it
      // keeps it (it refuses a harness without a journal).
      (c.harness === FURTHER_CHAT_HARNESS || c.core === true) &&
      (!input.coreOnly || c.core === true) &&
      c.legacyAgentId &&
      listed.has(c.legacyAgentId),
  );
  const created = [...further].filter((c) => !c.agentDefault).sort(
    (a, b) =>
      (a.createdAt ?? "\uffff").localeCompare(b.createdAt ?? "\uffff") || a.id.localeCompare(b.id),
  );
  const ordinalOf = new Map<string, number>();
  const counts = new Map<string, number>();
  for (const chat of created) {
    const n = (counts.get(chat.legacyAgentId as string) ?? 1) + 1;
    counts.set(chat.legacyAgentId as string, n);
    ordinalOf.set(chat.id, n);
  }
  for (const chat of further) {
    const agent = listed.get(chat.legacyAgentId as string)!;
    const n = ordinalOf.get(chat.id)!;
    const ownTitle = chat.agentDefault || (chat.title && chat.title !== agent.name) ? (chat.title || agent.name) : null;
    entries.push({
      key: `chat:${chat.id}`,
      kind: "agent",
      id: agent.id,
      title: ownTitle ?? agent.name,
      // A chat just made from the "New chat" draft has no activity in the
      // record yet (the first line lands a moment later): its creation
      // dates it, so it stands on top of Today, not last in Earlier.
      at: chat.lastActivityAt ?? chat.createdAt ?? null,
      // The agent's state is its own chat's; a further chat claims none.
      state: "idle",
      href: openIn(chat, `${chatEntryHref("agent", agent.id)}&chat=${encodeURIComponent(chat.id)}`),
      chatId: chat.id,
      ordinal: ownTitle ? undefined : n,
      model: chat.model ?? null,
      modelLabel: chat.modelLabel ?? null,
      harnessLabel: chat.harnessLabel ?? null,
      boxName: chat.boxName ?? null,
    });
  }

  for (const group of input.coreOnly ? [] : input.groups) {
    entries.push({
      key: `group:${group.id}`,
      kind: "group",
      id: group.id,
      title: group.name,
      at: later(group.last_message?.created_at, group.created_at),
      state: group.status === "waiting_gate" ? "waiting" : group.status === "running" ? "working" : "idle",
      href: chatEntryHref("group", group.id),
    });
  }

  // Heads only while they wait on an answer — a finished run is history, it
  // lives on the task, not in the chat list.
  for (const run of input.coreOnly ? [] : openHeadQuestions(input.headRuns)) {
    entries.push({
      key: `head:${run.run_id}`,
      kind: "head",
      id: run.run_id,
      title: run.title ?? run.run_id,
      at: run.created_at,
      state: "waiting",
      href: chatEntryHref("head", run.run_id),
    });
  }

  return entries.sort((a, b) => (b.at ? Date.parse(b.at) : 0) - (a.at ? Date.parse(a.at) : 0));
}

function sameDay(a: Date, b: Date): boolean {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

/** Split into the drawer's three sections; order inside each stays newest first. */
export function sectionChats(entries: ChatListEntry[], now: Date = new Date()): ChatListSections {
  const out: ChatListSections = { waiting: [], today: [], earlier: [] };
  for (const e of entries) {
    if (e.state === "waiting") out.waiting.push(e);
    else if (e.at && sameDay(new Date(e.at), now)) out.today.push(e);
    else out.earlier.push(e);
  }
  return out;
}

function dayBefore(now: Date): Date {
  const d = new Date(now);
  d.setDate(d.getDate() - 1);
  return d;
}

/** The template's groups below Today (24.12.2026): Yesterday, then Earlier.
 *  The data keeps one "earlier" list; the list splits it where it draws. */
export function splitYesterday(earlier: ChatListEntry[], now: Date = new Date()): { yesterday: ChatListEntry[]; older: ChatListEntry[] } {
  const before = dayBefore(now);
  const yesterday: ChatListEntry[] = [];
  const older: ChatListEntry[] = [];
  for (const e of earlier) (e.at && sameDay(new Date(e.at), before) ? yesterday : older).push(e);
  return { yesterday, older };
}

/** The quiet time at the end of a row: "14:02" today, "Yesterday" / "Gestern"
 *  the day before (the template's word), "14.11." / "Nov 14" before. */
export function chatRowTime(at: string | null, locale: string, now: Date = new Date()): string | null {
  if (!at) return null;
  const d = new Date(at);
  if (Number.isNaN(d.getTime())) return null;
  if (sameDay(d, now)) {
    return d.toLocaleTimeString(locale === "de" ? "de-CH" : "en-GB", { hour: "2-digit", minute: "2-digit" });
  }
  if (sameDay(d, dayBefore(now))) {
    const word = new Intl.RelativeTimeFormat(locale === "de" ? "de" : "en", { numeric: "auto" }).format(-1, "day");
    return word.charAt(0).toUpperCase() + word.slice(1);
  }
  return locale === "de"
    ? `${d.getDate()}.${d.getMonth() + 1}.`
    : d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

// ── "New chat" draft: who the agent chip offers (concept "Neuer Chat", P1 + P4) ──

/** A host agent counts as alive for "New chat" while its last heartbeat is
 *  younger than a day — the 90 s session rule above would hide an agent that
 *  merely dozed; a test agent silent for days must not be offered. */
export const NEW_CHAT_HOST_ALIVE_MS = 24 * 60 * 60 * 1000;

/** The facts of a session row the chip needs. */
export type NewChatAgent = {
  id: string;
  name: string;
  status: string;
  agent_runtime?: string | null;
  container_state?: string | null;
  last_seen_at?: string | null;
  can_start_chat?: boolean | null;
  /** The server's word: a chat of the chat core can begin with this agent. */
  can_start_core_chat?: boolean | null;
};

export type NewChatChoices<T extends NewChatAgent = NewChatAgent> = {
  /** Alive agents that can hold a further chat — a send makes a new chat. */
  canStart: T[];
  /** Alive agents with only their own chat — a tap opens that chat. */
  onlyOne: T[];
};

/** Alive for "New chat": host = heartbeat under 24 h; container = running
 *  (status not offline when the row carries no container fact). Archived
 *  never. */
export function isAgentAliveForNewChat(agent: NewChatAgent, now: Date = new Date()): boolean {
  if (agent.status === "archived") return false;
  if (agent.agent_runtime === "host") {
    if (!agent.last_seen_at) return false;
    const seen = Date.parse(agent.last_seen_at);
    return !Number.isNaN(seen) && now.getTime() - seen < NEW_CHAT_HOST_ALIVE_MS;
  }
  if (agent.container_state != null) return agent.container_state === "running";
  return agent.status !== "offline";
}

/**
 * The chip's two sections, in the order the rows came in. `newChatsOn` is
 * false while the chat record is off or the viewer is no admin (only admins
 * may create chats): then nobody gets a new chat and every alive agent opens
 * its own. Host agents get no further chats in this round, whatever a row
 * claims.
 */
export function newChatChoices<T extends NewChatAgent>(
  agents: readonly T[],
  opts: { newChatsOn: boolean; core?: boolean },
  now: Date = new Date(),
): NewChatChoices<T> {
  const alive = agents.filter((a) => isAgentAliveForNewChat(a, now));
  // The core runs: only agents whose chats it can hold are offered (the
  // server says it per agent); the others are left out, not dimmed.
  if (opts.core) return { canStart: opts.newChatsOn ? alive.filter((a) => a.can_start_core_chat === true) : [], onlyOne: [] };
  const can = (a: T) => opts.newChatsOn && a.can_start_chat === true && a.agent_runtime !== "host";
  return { canStart: alive.filter(can), onlyOne: alive.filter((a) => !can(a)) };
}

/** The agent the draft starts with: the last used one that can start a chat,
 *  else the first such; with none, the last used alive agent (its own chat),
 *  else the first; nobody alive → null. `recentAgentIds` newest first. */
export function defaultNewChatAgent<T extends NewChatAgent>(
  choices: NewChatChoices<T>,
  recentAgentIds: readonly string[],
): T | null {
  for (const list of [choices.canStart, choices.onlyOne]) {
    if (list.length === 0) continue;
    for (const id of recentAgentIds) {
      const hit = list.find((a) => a.id === id);
      if (hit) return hit;
    }
    return list[0];
  }
  return null;
}

/**
 * The first lines of a new chat, handed from the draft to the real chat it
 * became: the draft sent them already; the chat that opens next shows them
 * as its own echoes until the record confirms them, so no line blinks out
 * between the two screens. Taken once. Key: the record chat id, or
 * `agent:<id>` for an agent's own chat. Two quick sends hand over two lines.
 */
const handedMessages = new Map<string, string[]>();

export function handOverFirstMessage(key: string, text: string): void {
  handedMessages.set(key, [...(handedMessages.get(key) ?? []), text]);
}

export function takeHandedMessages(key: string): string[] {
  const texts = handedMessages.get(key) ?? [];
  handedMessages.delete(key);
  return texts;
}

/** The row's second line: program · model · box, each only when known
 *  ("omp · DeepSeek-V4.1-Flash · Box A"); "" when nothing is. */
export function rowMeta(entry: Pick<ChatListEntry, "harnessLabel" | "model" | "modelLabel" | "boxName">): string {
  return [entry.harnessLabel, modelDisplayName(entry.model, entry.modelLabel), entry.boxName].filter((p) => !!p && p.trim()).join(" · ");
}

/** Whole minutes since `since`, at least 1; null when unknown. */
export function waitedMinutes(since: string | null | undefined, now: Date = new Date()): number | null {
  if (!since) return null;
  const at = Date.parse(since);
  if (Number.isNaN(at)) return null;
  return Math.max(1, Math.floor((now.getTime() - at) / 60_000));
}

type Row = { key: string; state?: ChatListState; waitingSince?: string | null };
type Lists<E extends Row = ChatListEntry> = { waiting: E[]; pinned: E[]; today: E[]; earlier: E[] };

/**
 * A chat of the core that waits for the operator (the live look says so) goes
 * to "Needs you" — out of its day or "Pinned", never shown twice. The list
 * draws this, and the Chats badge and the menu dot count it (`needsYouCount`):
 * one function, so they cannot disagree. A chat is in "Needs you" once.
 */
export function liftWaiting<E extends Row, T extends Lists<E>>(view: T, waiting: ReadonlyMap<string, string | null>): T {
  if (waiting.size === 0) return view;
  const lifted: E[] = [];
  const keep = (list: E[]) =>
    list.filter((e) => {
      if (!waiting.has(e.key)) return true;
      lifted.push({ ...e, state: "waiting", waitingSince: waiting.get(e.key) ?? null });
      return false;
    });
  const pinned = keep(view.pinned ?? []);
  const today = keep(view.today);
  const earlier = keep(view.earlier);
  const waitingNow = view.waiting.map((e) =>
    waiting.has(e.key) ? { ...e, waitingSince: waiting.get(e.key) ?? e.waitingSince ?? null } : e,
  );
  const seen = new Set<string>();
  const once = [...waitingNow, ...lifted].filter((e) => !seen.has(e.key) && !!seen.add(e.key));
  return { ...view, waiting: once, pinned, today, earlier };
}
