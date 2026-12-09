"use client";

import { createContext, useContext } from "react";
import type { ToolEvent } from "@/lib/chatTypes";

/**
 * Which tool call of the chat runs RIGHT NOW (its `toolUseId ?? uuid`), or
 * null. ChatView knows it (the last event is a tool without a result while
 * the agent works — the same fact the status line names); the rows only
 * read it, so a running row and its group can shimmer (chat elements
 * redesign 01.12.2026) without each guessing on its own.
 */
export const RunningToolContext = createContext<string | null>(null);

export function toolKey(ev: Pick<ToolEvent, "toolUseId" | "uuid">): string {
  return ev.toolUseId ?? ev.uuid;
}

export function useIsToolRunning(ev: Pick<ToolEvent, "toolUseId" | "uuid">): boolean {
  const running = useContext(RunningToolContext);
  return running != null && running === toolKey(ev);
}
