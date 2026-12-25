"use client";

import { useMemo, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { joinLive, liveMs, stabilise, waitingOf, type LiveChat, type LiveLine } from "@/lib/liveStep";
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
function useLiveChats(): readonly LiveChat[] {
  const { data, isError } = useQuery({
    queryKey: LIVE_KEY,
    queryFn: async () => (await api.chatRecord.liveChats()).chats,
    // After a failed look the data of the look before is still held: it
    // says nothing about now, so it neither sets the pace nor is shown.
    refetchInterval: (query) => liveMs(query.state.status === "error" ? undefined : (query.state.data as LiveChat[] | undefined)),
    refetchIntervalInBackground: false,
    retry: false,
  });
  return !isError && Array.isArray(data) ? data : NONE;
}

export function useLiveSteps(entries: readonly Pick<ChatListEntry, "key" | "kind" | "id" | "chatId" | "state">[]): Map<string, LiveLine> {
  const chats = useLiveChats();
  const held = useRef<Map<string, LiveLine>>(new Map());
  return useMemo(() => {
    held.current = stabilise(held.current, joinLive(entries, chats));
    return held.current;
  }, [entries, chats]);
}

/** The rows whose chat waits for the operator now, with since when — the
 *  same one look as the live lines (one query, one cache). */
export function useLiveWaiting(entries: readonly Pick<ChatListEntry, "key" | "kind" | "id" | "chatId">[]): Map<string, string | null> {
  const chats = useLiveChats();
  return useMemo(() => waitingOf(entries, chats), [entries, chats]);
}
