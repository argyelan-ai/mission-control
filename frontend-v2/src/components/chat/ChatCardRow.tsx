"use client";

import { useTranslations } from "next-intl";
import { BuildingBlockBoundary } from "@/components/shared/BuildingBlockBoundary";
import { chatCardFor, type ChatCardContext, type ChatCardEntry } from "@/extensionPoints/chatCards";
import type { CardEvent, MessageEvent } from "@/lib/chatTypes";

/**
 * The card row as plain text, the shape every `chat.card` entry reads
 * (`ChatCardContext.ev`). Its text is what the `text` fallback shows: MC's
 * own stored text for a `text` card, else the card kind's name — never data
 * the card points at (ADR-113 §1: no stored title).
 */
export function cardMessageView(card: CardEvent): MessageEvent {
  const stored = card.snapshot?.text;
  return {
    kind: "message",
    uuid: card.uuid,
    ts: card.ts,
    role: "teammate",
    teammate: null,
    text: typeof stored === "string" ? stored : (card.cardKind ?? card.kind),
    model: null,
    sidechain: false,
  };
}

/** Draws the entry as its own component, so a render error is thrown inside
 *  the boundary around it. */
function CardBody({ entry, ctx }: { entry: ChatCardEntry; ctx: ChatCardContext }) {
  return <>{entry.render(ctx)}</>;
}

/**
 * A `kind = "card"` row of the chat (ADR-113 §2). The `chat.event` entry
 * `card` hands it here; the `chat.card` registry picks the entry by
 * `cardKind` and falls back per `CHAT_CARD_FALLBACK.card`. A crash stays in
 * its row, as for teammate rows in `ChatMessage`.
 */
export function ChatCardRow({ card, live = false }: { card: CardEvent; live?: boolean }) {
  const t = useTranslations("chat");
  const ev = cardMessageView(card);
  const entry = chatCardFor("card", card.cardKind, ev);
  if (!entry) return null;
  return (
    <BuildingBlockBoundary
      key={`${entry.id}:${card.uuid}`}
      entryId={entry.id}
      message={t("cards.crashed")}
      retryLabel={t("cards.reload")}
    >
      <CardBody entry={entry} ctx={{ ev, live, card }} />
    </BuildingBlockBoundary>
  );
}
