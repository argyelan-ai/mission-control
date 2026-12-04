/**
 * Extension point `chat.panel` — a side panel next to the chat (ADR-107,
 * ADR-099). One registry feeds every surface: the desktop header buttons
 * (`HeaderPanelButtons`), the phone ⋯ sheet (`ChatOptionsSheet`), the panel
 * title and body on the sessions page, and the group header's result button.
 *
 * A new panel is one `chatPanels.register({...})` call plus its two i18n keys.
 */
import type React from "react";
import { FileText, GitCompare, Globe } from "lucide-react";
import { DiffPanel } from "@/components/chat/DiffPanel";
import { BrowserLiveView } from "@/components/shared/BrowserLiveView";
import { ResultDocPanel } from "@/components/groupchat/ResultDocPanel";
import { createRegistry } from "./registry";
import type { EntryBase } from "./types";

/** The kinds of chat a panel can belong to (same words as `lib/chatHistory`). */
export type ChatPanelChatKind = "agent" | "group" | "head";

export interface ChatPanelContext {
  chatKind: ChatPanelChatKind;
  /** Agent chats; null while the agent list loads. */
  agent: { id: string; name: string } | null;
  /** Group chats; null while the group loads. */
  group: { id: string; roundsCompleted: number; status: string } | null;
  /** The chat is in a turn. */
  working: boolean;
  /** The panel lies over the chat (overlay mode). */
  compact: boolean;
}

export interface ChatPanelEntry extends EntryBase {
  chatKinds: readonly ChatPanelChatKind[];
  /** "header": MC draws the trigger (desktop header button + phone ⋯ sheet row).
   *  "host":   the chat view owns its trigger (the group header's result button, ADR-099 §1). */
  trigger: "header" | "host";
  render(ctx: ChatPanelContext): React.ReactNode;
}

/** The id of an open panel; any registered `chat.panel` entry. */
export type PanelId = string;

export const chatPanels = createRegistry<ChatPanelEntry>("chat.panel");

/** Ids hosts refer to when they open their own building block's panel. */
export const CHANGES_PANEL: PanelId = "diff";
export const GROUP_RESULT_PANEL: PanelId = "doc";

chatPanels.register({
  id: CHANGES_PANEL,
  buildingBlock: "changes",
  label: { key: "sessions.panels.diff", fallback: "Changes" },
  icon: GitCompare,
  order: 10,
  chatKinds: ["agent"],
  trigger: "header",
  render: ({ agent, working, compact }) =>
    agent ? <DiffPanel agentId={agent.id} refreshHot={working} compact={compact} /> : null,
});

chatPanels.register({
  id: "browser",
  buildingBlock: "browser",
  label: { key: "sessions.panels.browser", fallback: "Browser" },
  icon: Globe,
  order: 20,
  chatKinds: ["agent"],
  trigger: "header",
  render: ({ agent }) => <BrowserLiveView agentId={agent?.id} agentName={agent?.name} />,
});

chatPanels.register({
  id: GROUP_RESULT_PANEL,
  buildingBlock: "group-result",
  label: { key: "sessions.groups.resultPanel", fallback: "Result" },
  icon: FileText,
  order: 30,
  chatKinds: ["group"],
  trigger: "host",
  render: ({ group }) =>
    group ? (
      <ResultDocPanel
        groupId={group.id}
        latestVersion={group.roundsCompleted || null}
        updating={group.status === "running"}
      />
    ) : null,
});

/** The panels a chat of this kind offers, optionally only those with one trigger. */
export function panelsFor(kind: ChatPanelChatKind, trigger?: ChatPanelEntry["trigger"]): ChatPanelEntry[] {
  return chatPanels.all().filter((p) => p.chatKinds.includes(kind) && (!trigger || p.trigger === trigger));
}

/** True when `id` is a registered panel that belongs to a chat of this kind. */
export function panelFits(id: PanelId | null | undefined, kind: ChatPanelChatKind): id is PanelId {
  if (!id) return false;
  const entry = chatPanels.get(id);
  return !!entry && entry.chatKinds.includes(kind);
}
