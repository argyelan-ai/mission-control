"use client";

import { CORE_VIEW_PATH } from "@/lib/chatDoor";
import { useMemo, useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { usePathname } from "next/navigation";
import { api } from "@/lib/api";
import { buildChatList, sectionChats, type ChatListSections } from "@/lib/chatList";
import { useInbox } from "@/hooks/useInbox";

/**
 * The chats of the overview and the desktop column, loaded once. The query keys
 * are the sessions page's own (`["agents", "docker-sessions"]`, …), so on the
 * chat page React Query serves one set of requests to both. Approvals and
 * head questions come from `useInbox` — the same source as the tab badge, so
 * "Waiting for you" and the number on the Chat tab never disagree about
 * approvals and questions.
 */
/**
 * How often the chat list asks again: as before on the chat page, much
 * calmer everywhere else (shell review E1 — the docker-sessions list inspects
 * every container, and the desktop column now sits on every page).
 */
export function chatListPollMs(pathname: string): number {
  return pathname.startsWith("/sessions") ? 10_000 : 60_000;
}

/**
 * While CHAT_RECORD_ENABLED is off the record says so (`enabled: false`,
 * 200 — an older backend answered 404): then it is not asked again (one
 * request per page load, not one per poll). Any other failure keeps the
 * poll — the record may be back on the next one.
 */
export function recordPollMs(error: unknown, poll: number, data?: { enabled?: boolean; chats?: unknown } | null): number | false {
  if (data?.enabled === false) return false;
  return error instanceof Error && error.message.startsWith("API 404") ? false : poll;
}

/**
 * The further chat open on the chat page right now (chats slice S2), so the
 * list marks ITS row and not the agent's: the agent row and its further
 * chats share one agent id, and the shell has no `?chat=` of its own (it
 * sits on every page, outside the sessions page's Suspense boundary).
 * `ChatView` sets it while a further chat is open and clears it on leave.
 */
let openChatId: string | null = null;
const openChatListeners = new Set<() => void>();

export function setOpenChat(id: string | null): void {
  if (openChatId === id) return;
  openChatId = id;
  for (const l of openChatListeners) l();
}

function subscribeOpenChat(l: () => void): () => void {
  openChatListeners.add(l);
  return () => openChatListeners.delete(l);
}

export function useOpenChat(): string | null {
  return useSyncExternalStore(subscribeOpenChat, () => openChatId, () => null);
}

/** The key of the row to mark: the open further chat, else the chat the
 *  sessions page (or the new view's `/chat`) opened last; nothing off
 *  those pages. */
export function activeChatKey(
  pathname: string,
  recent: { kind: string; id: string } | undefined,
  openChat: string | null,
): string | null {
  if (!pathname.startsWith("/sessions") && pathname !== CORE_VIEW_PATH) return null;
  if (openChat) return `chat:${openChat}`;
  return recent ? `${recent.kind}:${recent.id}` : null;
}

export type ChatListResult = ChatListSections & {
  waitingCount: number;
  loaded: boolean;
  /** The chat core runs: the sections hold only chats of the core. */
  coreOn: boolean;
  /** Old chats (an agent's one endless chat, groups, heads) that wait for the
   *  person — not rows of these sections, but they must still be found:
   *  "Older chats" shows this number. 0 while the core is not running. */
  olderWaiting: number;
  /** How many old chats (agents, groups, heads) are not rows of these sections. */
  olderCount: number;
};

const NO_SECTIONS: ChatListSections = { waiting: [], today: [], earlier: [] };

export function useChatList(): ChatListResult {
  const poll = chatListPollMs(usePathname() ?? "/");
  const { data: dockerAgents, isSuccess: dockerLoaded } = useQuery({
    queryKey: ["agents", "docker-sessions"],
    queryFn: () => api.agents.listDockerSessions(),
    refetchInterval: poll,
  });
  const { data: hostAgents, isSuccess: hostLoaded } = useQuery({
    queryKey: ["agents", "host-sessions"],
    queryFn: () => api.agents.listHostSessions(),
    refetchInterval: poll,
  });
  const { data: groups } = useQuery({
    queryKey: ["groups"],
    queryFn: () => api.groups.list({ includeArchived: true }),
    refetchInterval: poll,
  });
  // Further chats of an agent (chats slice S2). While its flag is off the
  // record answers an empty list: then the list is exactly the one before.
  const { data: record, isPending: recordPending } = useQuery({
    queryKey: ["chat-record", "chats"],
    queryFn: () => api.chatRecord.listChats(),
    refetchInterval: (query) =>
      recordPollMs(query.state.error, poll, query.state.data as { enabled?: boolean } | undefined),
    retry: false,
  });
  const inbox = useInbox();

  // The core runs (the record says so): the list holds only its chats.
  const coreOn = record?.coreOn === true;
  const built = useMemo(() => {
    const input = {
      agents: [...(Array.isArray(dockerAgents) ? dockerAgents : []), ...(Array.isArray(hostAgents) ? hostAgents : [])],
      groups: (Array.isArray(groups) ? groups : []).filter((g) => !g.archived_at),
      headRuns: inbox.headQuestions,
      approvals: inbox.approvals,
      recordChats: Array.isArray(record?.chats) ? record.chats : [],
    };
    const all = buildChatList(input);
    if (!coreOn) return { sections: sectionChats(all), olderWaiting: 0, olderCount: 0 };
    const core = buildChatList({ ...input, coreOnly: true });
    const shown = new Set(core.map((e) => e.key));
    // An agent's own chat that lives in the core is shown as `chat:<id>`; the
    // old list has it as the row `agent:<id>`. It is the same chat: not older.
    for (const c of input.recordChats) if (c.agentDefault && c.legacyAgentId && shown.has(`chat:${c.id}`)) shown.add(`agent:${c.legacyAgentId}`);
    return {
      sections: sectionChats(core),
      olderWaiting: all.filter((e) => e.state === "waiting" && !shown.has(e.key)).length,
      olderCount: all.filter((e) => !shown.has(e.key)).length,
    };
  }, [dockerAgents, hostAgents, groups, record, coreOn, inbox.headQuestions, inbox.approvals]);

  // Until the record has answered nobody knows which kind of list this is:
  // show none (never the old list for a moment, then the new one).
  const known = !recordPending;
  const sections = known ? built.sections : NO_SECTIONS;

  return { ...sections, waitingCount: inbox.count, loaded: known && (dockerLoaded || hostLoaded), coreOn, olderWaiting: known ? built.olderWaiting : 0, olderCount: known ? built.olderCount : 0 };
}
