import { useState } from "react";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";

export interface Plan {
  on: boolean;
  /** The program has said which mode it is in. */
  known: boolean;
  asking: boolean;
  disabled: boolean;
  toggle: () => void;
}

/** Plan mode of a chat, or null when the chat offers none. Asked once per
 *  message field, so that every control of it shows the same. */
export function usePlan(session: ChatSession, chat: ChatSnapshot): Plan | null {
  const mode = chat.store.state?.mode;
  /** In a chat that has not begun it starts the agent's program first. */
  const [asking, setAsking] = useState(false);
  const other = mode?.options.find((o) => o.value !== "plan");
  if (!mode || !other || !mode.options.some((o) => o.value === "plan")) return null;
  const on = mode.value === "plan";
  return {
    on,
    known: mode.value !== null,
    asking,
    disabled: asking || chat.timeline.since !== null,
    toggle: () => {
      setAsking(true);
      void session.setMode(on ? other.value : "plan").finally(() => setAsking(false));
    },
  };
}
