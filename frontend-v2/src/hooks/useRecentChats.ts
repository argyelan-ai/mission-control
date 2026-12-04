"use client";

import { useEffect, useState } from "react";
import { loadRecentChats, RECENT_CHATS_EVENT, type ChatRef } from "@/lib/recentChats";

/** The last chats of this device, kept fresh when another screen opens one. */
export function useRecentChats(): ChatRef[] {
  const [recent, setRecent] = useState<ChatRef[]>([]);
  useEffect(() => {
    const load = () => setRecent(loadRecentChats());
    load();
    window.addEventListener(RECENT_CHATS_EVENT, load);
    window.addEventListener("storage", load);
    return () => {
      window.removeEventListener(RECENT_CHATS_EVENT, load);
      window.removeEventListener("storage", load);
    };
  }, []);
  return recent;
}
