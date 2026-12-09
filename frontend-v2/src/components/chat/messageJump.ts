/**
 * Jump to one message of a chat (search palette → "In messages").
 *
 * A search hit names a row of MC's chat record (`eventId`), its chat and the
 * record session it sits in. The link carries all three as URL parameters,
 * so the same link works from the palette, when that chat is already open,
 * and when it is shared:
 *
 *   /sessions?agent=<id>[&chat=<id>]&msg=<eventId>&msgChat=<chatId>&msgSession=<sessionId>
 *
 * The parameters are a one-shot command, not view state: the chat view
 * jumps once and the sessions page drops them again. A reload then shows
 * the chat as usual (no endless re-jump), and a second tap on the same hit
 * changes the URL again, so it jumps again.
 *
 * The record row's `event.uuid` is the id the chat view renders the row
 * with (the same id in the live transcript and in the record) — that is
 * what the view looks for on screen.
 */
import { request } from "@/lib/api";
import type { RecordHistoryPage } from "./useRecordChat";

export const MSG_PARAM = "msg";
export const MSG_CHAT_PARAM = "msgChat";
export const MSG_SESSION_PARAM = "msgSession";
const JUMP_PARAMS = [MSG_PARAM, MSG_CHAT_PARAM, MSG_SESSION_PARAM] as const;

/** How long the found message stays marked. */
export const JUMP_FLASH_MS = 1_500;
/** Page size and page cap of the lookup (the record allows 1000 per page). */
export const JUMP_LOOKUP_PAGE = 1_000;
export const JUMP_LOOKUP_MAX_PAGES = 5;

export type MessageJump = { eventId: string; chatId: string | null; sessionId: string | null };

/** The chat link of a hit plus the message to jump to. */
export function messageHitHref(
  baseHref: string,
  hit: { eventId?: string | null; chatId: string; sessionId?: string | null },
): string {
  if (!hit.eventId) return baseHref;
  const q = new URLSearchParams();
  q.set(MSG_PARAM, hit.eventId);
  q.set(MSG_CHAT_PARAM, hit.chatId);
  if (hit.sessionId) q.set(MSG_SESSION_PARAM, hit.sessionId);
  return `${baseHref}${baseHref.includes("?") ? "&" : "?"}${q.toString()}`;
}

/** The jump a URL asks for, or null. */
export function jumpOf(params: Pick<URLSearchParams, "get"> | null | undefined): MessageJump | null {
  const eventId = params?.get(MSG_PARAM) || null;
  if (!eventId) return null;
  return {
    eventId,
    chatId: params?.get(MSG_CHAT_PARAM) || null,
    sessionId: params?.get(MSG_SESSION_PARAM) || null,
  };
}

/** `url` with the jump parameters of `params` added (the sessions page
 *  rewrites its URL on arrival; the jump must survive that). */
export function carryJumpParams(url: string, params: Pick<URLSearchParams, "get"> | null | undefined): string {
  const jump = jumpOf(params);
  if (!jump) return url;
  return messageHitHref(url, { eventId: jump.eventId, chatId: jump.chatId ?? "", sessionId: jump.sessionId });
}

/** The query string without the jump parameters ("" when nothing is left). */
export function withoutJumpParams(search: string): string {
  const q = new URLSearchParams(search);
  for (const p of JUMP_PARAMS) q.delete(p);
  return q.toString();
}

export type FoundMessage = { uuid: string; sessionId: string | null };

/**
 * The record row `eventId` of `chatId`: its rendered id and its session.
 * Reads only the chat's messages (`kind=message`), inside the hit's session
 * when it is known, paging back at most `JUMP_LOOKUP_MAX_PAGES` pages.
 * null = not there (cleared, deleted, or further back than the cap).
 */
export async function findRecordMessage(
  chatId: string,
  eventId: string,
  sessionId: string | null,
): Promise<FoundMessage | null> {
  let before: string | null = null;
  for (let i = 0; i < JUMP_LOOKUP_MAX_PAGES; i++) {
    const q = new URLSearchParams({ limit: String(JUMP_LOOKUP_PAGE), kind: "message" });
    if (sessionId) q.set("sessionId", sessionId);
    if (before) q.set("before", before);
    const page: RecordHistoryPage = await request<RecordHistoryPage>(
      `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/history?${q.toString()}`,
    );
    const rows = page.events ?? [];
    const row = rows.find((r) => r.id === eventId);
    if (row) {
      const uuid = (row.event as { uuid?: unknown } | null)?.uuid;
      if (typeof uuid !== "string" || !uuid) return null;
      return { uuid, sessionId: row.sessionId ?? sessionId };
    }
    if (!page.hasMore || rows.length === 0) return null;
    before = rows[0].id;
  }
  return null;
}
