/**
 * Extension point `chat.event` — how a chat event kind is handled and drawn
 * in the chat stream (ADR-107 §3; built in PR E1 of ADR-113).
 *
 * One entry per kind that is a ROW of the timeline. The registry owns:
 * - whether a kind is a row at all: the stream reducer keeps a kind with an
 *   entry (`isTimelineKind`) and drops every other kind, as it always did;
 * - how the row is drawn (`render`), through `renderChatEvent`, inside an
 *   error boundary (ADR-107 §2.7);
 * - whether the row stays visible at every detail level (`everyLevel`).
 *
 * Not here, on purpose: side slots and signals (`state`, `usage`, `preview`,
 * `tool_output`, `todo`, `mode`, `elicitation_result`, `session_changed`) are
 * reducer state, never rows; the slot effects of `message`, `tool` and
 * `thinking` (ending a preview, a live output, a running thought) stay in the
 * reducer next to the slots they touch.
 *
 * The `card` entry hands a `kind = "card"` row to `chat.card` (ADR-113 §2):
 * cards are not entries of this registry themselves, they need a resolver
 * and a data shape.
 *
 * Closed to foreign building blocks (`CHAT_EVENTS_OPEN_TO_EXTENSIONS`): an
 * event renderer sees every chat row, sealed chats included. Opening it
 * needs its own ADR. A new kind is one `register()` call in this file and
 * two i18n keys.
 */
import type React from "react";
import { useTranslations } from "next-intl";
import { Bell, Brain, LayoutList, MessageCircleQuestion, MessageSquare, SquareTerminal, Wrench } from "lucide-react";
import { BuildingBlockBoundary } from "@/components/shared/BuildingBlockBoundary";
import { ChatCardRow } from "@/components/chat/ChatCardRow";
import { ChatMessage } from "@/components/chat/ChatMessage";
import { CommandRow } from "@/components/chat/CommandRow";
import { ElicitationCard } from "@/components/chat/ElicitationCard";
import { NotificationRow } from "@/components/chat/NotificationRow";
import { ThinkingRow } from "@/components/chat/ThinkingRow";
import { ToolRow } from "@/components/chat/ToolRow";
import type { DetailLevel } from "@/components/chat/chatOptions";
import type { ElicitationResultEvent, TimelineChatEvent } from "@/lib/chatTypes";
import { createRegistry } from "./registry";
import type { EntryBase } from "./types";

export interface ChatEventContext {
  ev: TimelineChatEvent;
  detailLevel: DetailLevel;
  /** Show the model badge on this answer. */
  showModel: boolean;
  /** The agent is working on exactly this row right now. */
  live: boolean;
  /** The search jump just landed on this row. */
  flash: boolean;
  /** Fate of each question card by `elicitationId`. */
  elicitationResults: Record<string, ElicitationResultEvent>;
  /** Who may answer a question card; `null` = read only. */
  answerAgentId: string | null;
  /** The further chat the row belongs to; `null`/undefined = the agent's own. */
  chatId?: string | null;
}

export interface ChatEventEntry extends EntryBase {
  /** The row stays visible at every detail level (a question, a card). */
  everyLevel?: boolean;
  render(ctx: ChatEventContext): React.ReactNode;
}

export const chatEvents = createRegistry<ChatEventEntry>("chat.event");

/** ADR-107/ADR-113: no foreign building block may add an entry. */
export const CHAT_EVENTS_OPEN_TO_EXTENSIONS = false as const;

/** A kind with an entry is a timeline row; the reducer drops any other. */
export function isTimelineKind(kind: string): boolean {
  return chatEvents.has(kind);
}

/** The row stays visible at every detail level. */
export function shownAtEveryLevel(ev: TimelineChatEvent): boolean {
  return chatEvents.get(ev.kind)?.everyLevel === true;
}

type Of<K extends TimelineChatEvent["kind"]> = Extract<TimelineChatEvent, { kind: K }>;
/** The entry's own event type: only its kind ever reaches its `render`. */
const as = <K extends TimelineChatEvent["kind"]>(ctx: ChatEventContext) => ctx.ev as Of<K>;

/** Draws the entry as its own component, so a render error is thrown inside
 *  the boundary around it. */
function EventBody({ entry, ctx }: { entry: ChatEventEntry; ctx: ChatEventContext }) {
  return <>{entry.render(ctx)}</>;
}

function ChatEventRow({ entry, ctx }: { entry: ChatEventEntry; ctx: ChatEventContext }) {
  const t = useTranslations("chat");
  return (
    <BuildingBlockBoundary entryId={entry.id} message={t("cards.crashed")} retryLabel={t("cards.reload")}>
      <EventBody entry={entry} ctx={ctx} />
    </BuildingBlockBoundary>
  );
}

/** Tool and thought rows pad 16 px; an answer pads 20 px from `md` up. This
 *  puts their icons on the answer's text edge on desktop too (K9: no two
 *  edges 4 px apart). */
const WORK_ROW_EDGE = "md:px-1";

/** One timeline row, drawn by the entry of its kind; no entry → nothing. */
export function renderChatEvent(ctx: ChatEventContext): React.ReactNode {
  const entry = chatEvents.get(ctx.ev.kind);
  if (!entry) return null;
  // toolUseId ?? uuid: parallel tool calls in one assistant turn share the
  // turn's uuid but carry distinct toolUseIds (useChatStream.ts).
  const id = ctx.ev.kind === "tool" ? (ctx.ev.toolUseId ?? ctx.ev.uuid) : ctx.ev.uuid;
  return <ChatEventRow key={`${ctx.ev.kind}:${id}`} entry={entry} ctx={ctx} />;
}

chatEvents.register({
  id: "message",
  buildingBlock: "core",
  label: { key: "chat.events.message", fallback: "Message" },
  icon: MessageSquare,
  order: 10,
  // `data-msg-uuid`: the search palette's jump finds the row by it
  // (messageJump.ts); `data-jump-flash` marks it for a moment.
  render: (ctx) => {
    const ev = as<"message">(ctx);
    return (
      <div data-msg-uuid={ev.uuid} data-jump-flash={ctx.flash ? "true" : undefined} className="chat-jump-target">
        <ChatMessage ev={ev} showModel={ctx.showModel} live={ctx.live} />
      </div>
    );
  },
});

chatEvents.register({
  id: "tool",
  buildingBlock: "core",
  label: { key: "chat.events.tool", fallback: "Tool call" },
  icon: Wrench,
  order: 20,
  // Anchored: opening a row keeps it where it was tapped (no jump).
  render: (ctx) => (
    <div className={WORK_ROW_EDGE}>
      <ToolRow ev={as<"tool">(ctx)} detailLevel={ctx.detailLevel} anchored />
    </div>
  ),
});

chatEvents.register({
  id: "thinking",
  buildingBlock: "core",
  label: { key: "chat.events.thinking", fallback: "Thinking" },
  icon: Brain,
  order: 30,
  render: (ctx) => (
    <div className={WORK_ROW_EDGE}>
      <ThinkingRow ev={as<"thinking">(ctx)} detailLevel={ctx.detailLevel} />
    </div>
  ),
});

chatEvents.register({
  id: "command",
  buildingBlock: "core",
  label: { key: "chat.events.command", fallback: "Command" },
  icon: SquareTerminal,
  order: 40,
  render: (ctx) => <CommandRow ev={as<"command">(ctx)} detailLevel={ctx.detailLevel} />,
});

chatEvents.register({
  id: "notification",
  buildingBlock: "core",
  label: { key: "chat.events.notification", fallback: "Notification" },
  icon: Bell,
  order: 50,
  render: (ctx) => <NotificationRow ev={as<"notification">(ctx)} />,
});

// A question to the operator: visible at every level, answerable only where
// someone may answer (read only for a head's transcript and a non-admin).
chatEvents.register({
  id: "elicitation",
  buildingBlock: "core",
  label: { key: "chat.events.elicitation", fallback: "Question" },
  icon: MessageCircleQuestion,
  order: 60,
  everyLevel: true,
  render: (ctx) => {
    const ev = as<"elicitation">(ctx);
    return (
      <ElicitationCard
        ev={ev}
        result={ctx.elicitationResults[ev.elicitationId] ?? null}
        agentId={ctx.answerAgentId}
        chatId={ctx.chatId ?? undefined}
      />
    );
  },
});

// A card (ADR-113): handed to `chat.card`, which picks the entry by its card
// kind. What a card shows is what the answer was about, so it stays visible
// at every level.
chatEvents.register({
  id: "card",
  buildingBlock: "core",
  label: { key: "chat.events.card", fallback: "Card" },
  icon: LayoutList,
  order: 70,
  everyLevel: true,
  render: (ctx) => <ChatCardRow card={as<"card">(ctx)} live={ctx.live} />,
});
