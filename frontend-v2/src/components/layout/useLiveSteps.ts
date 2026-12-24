"use client";

import { useMemo, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { joinLive, liveMs, stabilise, type LiveChat, type LiveLine } from "@/lib/liveStep";
import type { ChatListEntry } from "@/lib/chatList";

export const LIVE_KEY = ["chat-record", "live"] as const;
const NONE: LiveChat[] = [];

/**
 * What each chat of the list does right now — one small read-only question
 * for all chats at once, no stream of its own. Every 2 s while a chat works
 * and the page is in front (React Query pauses a hidden page), else every
 * 10 s. An answer that says the same as the one before is the same object, so
 * a calm list is not drawn again.
 */
export function useLiveSteps(entries: readonly Pick<ChatListEntry, "key" | "kind" | "id" | "chatId" | "state">[]): Map<string, LiveLine> {
  const { data } = useQuery({
    queryKey: LIVE_KEY,
    queryFn: async () => (await api.chatRecord.liveChats()).chats,
    refetchInterval: (query) => liveMs(query.state.data as LiveChat[] | undefined),
    refetchIntervalInBackground: false,
    retry: false,
  });
  const chats = Array.isArray(data) ? data : NONE;
  const held = useRef<Map<string, LiveLine>>(new Map());
  return useMemo(() => {
    held.current = stabilise(held.current, joinLive(entries, chats));
    return held.current;
  }, [entries, chats]);
}
