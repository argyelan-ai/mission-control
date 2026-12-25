"use client";

import { useEffect, useState, useSyncExternalStore } from "react";
import { ChatSession, type ChatSnapshot } from "./session";
import { getStoredUser } from "@/lib/api";
import { currentTab } from "./tab";
import { httpTransport, type Transport } from "./transport";

/** The open chat `chatId`. Mount it with `key={chatId}`: one session, one chat.
 *  `transport`: another way to the server for a chat that is not made yet
 *  (`draftTransport`); `chatId` then only names its place on this device. */
export function useChat(chatId: string, transport?: () => Transport): { session: ChatSession; chat: ChatSnapshot } {
  const [session] = useState(() => new ChatSession(chatId, transport ? transport() : httpTransport(chatId), { userId: getStoredUser()?.id, person: () => getStoredUser()?.id ?? null, tab: currentTab() }));
  const chat = useSyncExternalStore(session.subscribe, session.getSnapshot, session.getSnapshot);
  useEffect(() => {
    session.start();
    const visible = () => session.seen(document.visibilityState === "visible");
    // Opened behind another tab: nobody looks at it yet.
    if (document.visibilityState === "hidden") visible();
    window.addEventListener("online", session.wake);
    window.addEventListener("offline", session.sleep);
    document.addEventListener("visibilitychange", visible);
    // Fires in the other tabs only: somebody signed out or in there.
    window.addEventListener("storage", session.checkPerson);
    return () => {
      window.removeEventListener("online", session.wake);
      window.removeEventListener("offline", session.sleep);
      document.removeEventListener("visibilitychange", visible);
      window.removeEventListener("storage", session.checkPerson);
      session.stop();
    };
  }, [session]);
  return { session, chat };
}
