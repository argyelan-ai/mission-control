/**
 * Which view a chat opens in — the one answer every door asks.
 *
 * A chat whose record says `core: true` lives in the chat core (ADR-117) and
 * is read only by the new chat view at `/chat?id=<chat id>`; the old view
 * cannot read its rows (plan PR 10, way A). Every other chat opens on the
 * sessions page as before.
 *
 * The doors: the rows of the chat list (`buildChatList`), the sessions page
 * for any address that names a chat there (search hits, notifications and
 * their phone links, "last chat", pinned rows, a link typed by hand all land
 * on `/sessions?agent=…[&chat=…]`), and the `/chat` page itself for a chat
 * that is not in the core. None of them decides on its own.
 *
 * Pure: no React, no fetching.
 */
import type { RecordChat } from "@/lib/api";
import { chatUrl } from "@/lib/chatHistory";

/** The new chat view's page. */
export const CORE_VIEW_PATH = "/chat";

export type DoorChat = Pick<RecordChat, "id" | "agentDefault" | "legacyAgentId"> & { core?: boolean };

/** The new view's address of one chat. */
export function coreViewHref(chatId: string): string {
  return `${CORE_VIEW_PATH}?id=${encodeURIComponent(chatId)}`;
}

/** The old view's address of one chat: an agent's own chat is the agent's
 *  row, a further chat rides on it with `&chat=`. Null for a chat of no
 *  agent (the old view has no place for it). */
export function todaysChatHref(chat: DoorChat): string | null {
  if (!chat.legacyAgentId) return null;
  const own = chatUrl("agent", chat.legacyAgentId);
  return chat.agentDefault ? own : `${own}&chat=${encodeURIComponent(chat.id)}`;
}

/** THE choice: the new view for a chat in the core, else `todays` — the
 *  address the caller would have used (with its own markers, such as the
 *  list's `enter=1`). */
export function openIn(chat: DoorChat | undefined, todays: string): string {
  if (chat?.core !== true) return todays;
  // Today's entry marker goes along (lib/chatHistory.ts): `/chat` then puts
  // the chats list beneath the chat on the phone when it came from outside.
  return new URLSearchParams(todays.split("?")[1] ?? "").get("enter") === "1" ? `${coreViewHref(chat.id)}&enter=1` : coreViewHref(chat.id);
}

/** Where this chat opens. */
export function chatDoorHref(chat: DoorChat): string | null {
  return openIn(chat, todaysChatHref(chat) ?? "") || null;
}

/** The record chat an old-view address names: `?agent=A&chat=C` names C,
 *  `?agent=A` alone the agent's own chat. */
export function chatNamedBy<T extends DoorChat>(chats: readonly T[], agentId: string, chatId: string | null): T | undefined {
  if (chatId) return chats.find((c) => c.id === chatId);
  return chats.find((c) => c.agentDefault && c.legacyAgentId === agentId);
}

/** For an address of the old view: the new view's address when the chat it
 *  names is in the core, else null (it opens where it is). */
export function coreDoorFor(chats: readonly DoorChat[], agentId: string, chatId: string | null): string | null {
  const chat = chatNamedBy(chats, agentId, chatId);
  return openIn(chat, "") || null;
}

/** The newest chat of the core (by its last activity, else its creation):
 *  where the start page goes. Archived chats and chats outside the core
 *  never; null when there is none. */
export function newestCoreChat<T extends { id: string; core?: boolean; archived?: boolean; lastActivityAt?: string | null; createdAt?: string | null }>(
  chats: readonly T[],
): T | null {
  const at = (c: T) => Date.parse(c.lastActivityAt ?? c.createdAt ?? "") || 0;
  let best: T | null = null;
  for (const c of chats) {
    if (c.core !== true || c.archived) continue;
    if (!best || at(c) > at(best)) best = c;
  }
  return best;
}
