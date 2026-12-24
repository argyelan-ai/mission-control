"use client";

/** Says aloud what a sighted reader notices: how an answer ended, that the agent
 *  waits for one, that a message did not go out. Only what happened while the
 *  chat was open, and never more than is known: "finished" is an answer that
 *  came to its end. */
import { useRef } from "react";
import { useTranslations } from "next-intl";
import type { ChatSnapshot } from "@/lib/chatCore/session";
import { comparePosition, type Position } from "@/lib/chatCore/store";
import type { TurnEvent } from "@/lib/chatCore/types";

interface Heard {
  work: boolean;
  ask: string;
  notSent: ReadonlySet<string>;
  running: ReadonlySet<string>;
  /** Nobody could say that everything has stopped. */
  unconfirmed: boolean;
  /** The last turn there was: one behind it is new, one before it was only loaded. */
  last: Position | null;
}

/** The words for an end, in the terms of the line that stands under the message. */
function wordsOf(turn: TurnEvent) {
  if (turn.code === "empty_turn") return "message.empty" as const;
  if (turn.code === "mode_not_set") return "message.lost" as const;
  if (turn.code === "stop_incomplete") return "turn.stopUnconfirmed" as const;
  if (turn.reason === "completed") return "say.finished" as const;
  if (turn.reason === "cancelled") return "say.stopped" as const;
  return "message.broken" as const;
}

export function Announcer({ chat }: { chat: ChatSnapshot }) {
  const t = useTranslations("conversation");
  const { loaded } = chat.store;
  const turns = chat.timeline.items.flatMap((i) => (i.type === "turn" && i.turnId && i.turn ? [{ id: i.turnId, turn: i.turn, at: i.at }] : []));
  const now: Heard = {
    work: chat.timeline.work !== null,
    ask: chat.timeline.items.flatMap((i) => (i.type === "turn" ? i.waiting.map((w) => w.key) : [])).join(" "),
    notSent: new Set(chat.outbox.flatMap((i) => (i.phase === "failed" ? [i.messageId] : []))),
    running: new Set(turns.flatMap((x) => (x.turn.status === "running" ? [x.id] : []))),
    unconfirmed: chat.timeline.stopUnconfirmed,
    last: turns.at(-1)?.at ?? null,
  };
  const was = useRef<Heard | null>(null);
  const said = useRef("");
  if (loaded) {
    const before = was.current;
    if (before) {
      // Of what is new: with a permission among it, that is what has to be known.
      const had = new Set(before.ask.split(" "));
      const permits = chat.timeline.items.some((i) => i.type === "turn" && i.waiting.some((w) => w.request.type === "permission" && !had.has(w.key)));
      const ended = turns.findLast((x) => x.turn.status === "ended" && (before.running.has(x.id) || !before.last || comparePosition(x.at, before.last) > 0));
      if (now.ask && now.ask !== before.ask) said.current = t(permits ? "say.permits" : "say.waits");
      else if (ended) said.current = t(wordsOf(ended.turn));
      else if (before.unconfirmed && !now.unconfirmed && !now.work) said.current = t("say.stopped");
      else if ([...now.notSent].some((id) => !before.notSent.has(id))) said.current = t("message.notSent");
      else if (!before.work && now.work) said.current = "";
    }
    was.current = now;
  }
  return <p role="status" data-region="say" className="sr-only">{said.current}</p>;
}
