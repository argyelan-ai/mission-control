/**
 * Extension point `chat.card` — a special row in the chat (ADR-113 §2,
 * amends ADR-107 §3; was the hardwired place `chat.teammate`).
 *
 * Two inputs ask this one registry:
 * - `teammate`: a row "from outside" (`role: "teammate"`), keyed by its
 *   `source.kind`; a row without an origin is plain text (`text`);
 * - `card`: a `kind = "card"` chat event (ADR-113 §1; written from PR W on),
 *   handed over by the `chat.event` entry `card` (`ChatCardRow`).
 *
 * Two kinds of entries (`data`): `inline` draws from the event itself;
 * `resolved` draws what the backend resolver returns and has a backend twin
 * in `backend/app/cards/` (parity test: `__tests__/chatCards.parity.test.ts`).
 *
 * The fallback per input is data (`CHAT_CARD_FALLBACK`), not an `if`. An
 * entry that needs a field the row lacks (`needs`) also falls back — e.g. a
 * switch row without its record line draws as an event card, as before.
 *
 * Closed to foreign building blocks (`CHAT_CARDS_OPEN_TO_EXTENSIONS`): a
 * foreign renderer in a sealed chat would sit outside the plain-text rule.
 * Opening it needs its own ADR. A new kind is one `register()` call in this
 * file, two i18n keys and — for `resolved` — one backend `CardKind`.
 */
import type React from "react";
import { AlertTriangle, ArrowLeftRight, Info, Inbox, Text } from "lucide-react";
import { ChatErrorCard } from "@/components/chat/ChatErrorCard";
import { ChatNoticeCard } from "@/components/chat/ChatNoticeCard";
import { EventCard } from "@/components/chat/EventCard";
import { SwitchCard } from "@/components/chat/SwitchCard";
import { TeammateTextRow } from "@/components/chat/TeammateTextRow";
import type { CardEvent, MessageEvent } from "@/lib/chatTypes";
import { createRegistry } from "./registry";
import type { EntryBase } from "./types";

export interface ChatCardContext {
  ev: MessageEvent;
  /** The agent is working on exactly this row right now. */
  live: boolean;
  /** Only for the `card` input: the card row itself (its `ref`, `origin`,
   *  `snapshot`). `ev` is then the row as plain text (`cardMessageView`). */
  card?: CardEvent;
}

/** Fields of the event an entry draws from. */
export type ChatCardField = "source" | "switchInfo";

export interface ChatCardEntry extends EntryBase {
  /** `inline`: drawn from the event itself, no backend twin.
   *  `resolved`: drawn from the backend resolver's answer; needs a backend twin. */
  data: "inline" | "resolved";
  /** Event fields this entry needs; a row without one of them falls back. */
  needs?: readonly ChatCardField[];
  render(ctx: ChatCardContext): React.ReactNode;
}

export const chatCards = createRegistry<ChatCardEntry>("chat.card");

/** The entry each input falls back to when its kind has no fitting entry. */
export const CHAT_CARD_FALLBACK = { teammate: "event", card: "text" } as const;
export type ChatCardInput = keyof typeof CHAT_CARD_FALLBACK;

/** ADR-113 §2: no foreign building block may add an entry. */
export const CHAT_CARDS_OPEN_TO_EXTENSIONS = false as const;

/** The kind a teammate row asks for: its origin, or `text` without one. */
export function teammateCardKind(ev: MessageEvent): string {
  return ev.source?.kind ?? "text";
}

const fits = (entry: ChatCardEntry | undefined, ev: MessageEvent): entry is ChatCardEntry =>
  !!entry && (entry.needs ?? []).every((field) => ev[field] != null);

/** The entry that draws this row: the one for its kind, else the input's fallback. */
export function chatCardFor(
  input: ChatCardInput,
  kind: string | null | undefined,
  ev: MessageEvent,
): ChatCardEntry | undefined {
  const own = kind ? chatCards.get(kind) : undefined;
  if (fits(own, ev)) return own;
  const fallback = chatCards.get(CHAT_CARD_FALLBACK[input]);
  return fits(fallback, ev) ? fallback : undefined;
}

/** Ids of the `resolved` entries — the ones with a backend twin. */
export function resolvedCardIds(): string[] {
  return chatCards
    .all()
    .filter((e) => e.data === "resolved")
    .map((e) => e.id)
    .sort();
}

// A failure of the chat daemon is not feedback but a state: its own red
// card instead of the neutral strip (spec docs/specs/chat-over-acp.md).
chatCards.register({
  id: "error",
  buildingBlock: "core",
  label: { key: "chat.cards.error", fallback: "Error" },
  icon: AlertTriangle,
  order: 10,
  data: "inline",
  render: ({ ev }) => <ChatErrorCard ev={ev} />,
});

// A decision by MC for the operator (e.g. model fallback after a runtime
// switch) — visible, but not an error.
chatCards.register({
  id: "notice",
  buildingBlock: "core",
  label: { key: "chat.cards.notice", fallback: "Notice from MC" },
  icon: Info,
  order: 20,
  data: "inline",
  render: ({ ev }) => <ChatNoticeCard ev={ev} />,
});

// A switch of the chat to another pair (ADR-105) — from MC's record, not
// from the transcript. Without its record line it draws as an event card.
chatCards.register({
  id: "switch",
  buildingBlock: "core",
  label: { key: "chat.cards.switch", fallback: "Runtime switch" },
  icon: ArrowLeftRight,
  order: 30,
  data: "inline",
  needs: ["switchInfo"],
  render: ({ ev }) => (ev.switchInfo ? <SwitchCard info={ev.switchInfo} /> : null),
});

// Feedback from a subagent / another session, a task brief, a nudge, a
// delivered message: one collapsed card with motif and word.
chatCards.register({
  id: "event",
  buildingBlock: "core",
  label: { key: "chat.cards.event", fallback: "Message from outside" },
  icon: Inbox,
  order: 40,
  data: "inline",
  needs: ["source"],
  render: ({ ev, live }) => (ev.source ? <EventCard ev={ev} source={ev.source} live={live} /> : null),
});

// Plain text: a teammate row whose origin the parser does not know.
chatCards.register({
  id: "text",
  buildingBlock: "core",
  label: { key: "chat.cards.text", fallback: "Text" },
  icon: Text,
  order: 50,
  data: "inline",
  render: ({ ev }) => <TeammateTextRow ev={ev} />,
});
