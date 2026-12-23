"use client";

/** Says aloud what a sighted reader notices: the answer is there, or the agent
 *  waits for one. Only what happened while the chat was open. */
import { useRef } from "react";
import { useTranslations } from "next-intl";
import type { ChatSnapshot } from "@/lib/chatCore/session";

export function Announcer({ chat }: { chat: ChatSnapshot }) {
  const t = useTranslations("conversation.say");
  const { loaded } = chat.store;
  const now = { work: chat.timeline.work !== null, ask: chat.timeline.items.flatMap((i) => (i.type === "turn" ? i.waiting.map((w) => w.key) : [])).join(" ") };
  const was = useRef<{ work: boolean; ask: string } | null>(null);
  const said = useRef("");
  if (loaded) {
    if (was.current) {
      if (now.ask && now.ask !== was.current.ask) said.current = t("waits");
      else if (was.current.work && !now.work) said.current = t(chat.timeline.items.findLast((i) => i.type === "turn")?.turn?.reason === "cancelled" ? "stopped" : "finished");
      else if (!was.current.work && now.work) said.current = "";
    }
    was.current = now;
  }
  return <p role="status" data-region="say" className="sr-only">{said.current}</p>;
}
