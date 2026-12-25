"use client";

import { useEffect, useState, useSyncExternalStore } from "react";
import { ChatSession, type ChatSnapshot } from "./session";
import { getStoredUser } from "@/lib/api";
import { createOutbox } from "./outbox";
import { currentTab } from "./tab";
import { httpTransport, type Transport } from "./transport";

/** "New chat", another agent is picked: the typed text and its quotes go along
 *  to its field. Files stay: they were uploaded to the agent they were attached for. */
export function carryDraftText(from: string, to: string): void {
  if (from === to) return;
  const box = (chatId: string) => createOutbox(chatId, window.localStorage, getStoredUser()?.id ?? "", currentTab().name);
  const [source, target] = [box(from), box(to)];
  const typed = source.draft();
  const quotes = typed.quotes ?? [];
  if (!typed.text.trim() && !quotes.length) return;
  const there = target.draft();
  const text = !typed.text.trim() ? there.text : there.text.trim() ? `${there.text}\n\n${typed.text}` : typed.text;
  target.saveDraft({ text, files: there.files, quotes: [...new Set([...(there.quotes ?? []), ...quotes])] });
  source.saveDraft({ text: "", files: typed.files });
}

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
