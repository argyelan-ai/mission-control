"use client";

import { useEffect, useState, useSyncExternalStore } from "react";
import { ChatSession, type ChatSnapshot } from "./session";
import { getStoredUser } from "@/lib/api";
import { httpTransport } from "./transport";

/** The open chat `chatId`. Mount it with `key={chatId}`: one session, one chat. */
export function useChat(chatId: string): { session: ChatSession; chat: ChatSnapshot } {
  const [session] = useState(() => new ChatSession(chatId, httpTransport(chatId), { userId: getStoredUser()?.id }));
  const chat = useSyncExternalStore(session.subscribe, session.getSnapshot, session.getSnapshot);
  useEffect(() => {
    session.start();
    const visible = () => document.visibilityState === "visible" && session.wake();
    window.addEventListener("online", session.wake);
    window.addEventListener("offline", session.sleep);
    document.addEventListener("visibilitychange", visible);
    return () => {
      window.removeEventListener("online", session.wake);
      window.removeEventListener("offline", session.sleep);
      document.removeEventListener("visibilitychange", visible);
      session.stop();
    };
  }, [session]);
  return { session, chat };
}
