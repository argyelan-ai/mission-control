/**
 * Extension point `chat.panel` — a side panel next to the chat (ADR-107,
 * ADR-099). One registry feeds every surface: the desktop header buttons
 * (`HeaderPanelButtons`), the phone ⋯ sheet (`ChatOptionsSheet`), the panel
 * title and body on the sessions page, and the group header's result button.
 *
 * A new panel is one `chatPanels.register({...})` call plus its two i18n keys.
 */
import type React from "react";
import { FileText, GitCompare, Globe, Lock } from "lucide-react";
import { DiffPanel } from "@/components/chat/DiffPanel";
import { SealPanel, SealSummary } from "@/components/chat/SealPanel";
import { BrowserLiveView } from "@/components/shared/BrowserLiveView";
import { ResultDocPanel } from "@/components/groupchat/ResultDocPanel";
import { createRegistry } from "./registry";
import type { EntryBase } from "./types";

/** The kinds of chat a panel can belong to (same words as `lib/chatHistory`). */
export type ChatPanelChatKind = "agent" | "group" | "head";

/** The agent a panel is asked about. `sealed`: a sealed place (ADR-110). */
export type ChatPanelAgent = { id: string; name: string; sealed?: boolean | null };

export interface ChatPanelContext {
  chatKind: ChatPanelChatKind;
  /** Agent chats; null while the agent list loads. */
  agent: ChatPanelAgent | null;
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
  /** Offered only for the agents this says yes to — a capability of the
   *  agent (`sealed`), never its name. Absent = every agent of `chatKinds`. */
  appliesTo?(agent: ChatPanelAgent | null): boolean;
  /** A line under the panel's row in the phone ⋯ sheet (what the panel is
   *  about, read at a glance). Absent = the label alone. */
  sheetDetail?(agent: ChatPanelAgent): React.ReactNode;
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
  // A sealed place has no workspace to show changes of (ADR-110).
  appliesTo: (agent) => agent?.sealed !== true,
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
  // A sealed place has no browser and no network (ADR-110).
  appliesTo: (agent) => agent?.sealed !== true,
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

/** The seal of a sealed place: what it may read, its model, the admin's way
 *  out (ADR-110 7a). Only for a sealed place. */
export const SEAL_PANEL: PanelId = "seal";

chatPanels.register({
  id: SEAL_PANEL,
  buildingBlock: "seal",
  label: { key: "sessions.panels.seal", fallback: "Sealed" },
  icon: Lock,
  order: 5,
  chatKinds: ["agent"],
  trigger: "header",
  appliesTo: (agent) => agent?.sealed === true,
  sheetDetail: (agent) => <SealSummary agentId={agent.id} />,
  render: ({ agent }) => (agent ? <SealPanel agentId={agent.id} agentName={agent.name} /> : null),
});

function applies(entry: ChatPanelEntry, agent: ChatPanelAgent | null | undefined): boolean {
  return !entry.appliesTo || entry.appliesTo(agent ?? null);
}

/** The panels a chat of this kind offers, optionally only those with one
 *  trigger; `agent` drops the entries that do not apply to it. */
export function panelsFor(
  kind: ChatPanelChatKind,
  trigger?: ChatPanelEntry["trigger"],
  agent?: ChatPanelAgent | null,
): ChatPanelEntry[] {
  return chatPanels
    .all()
    .filter((p) => p.chatKinds.includes(kind) && (!trigger || p.trigger === trigger) && applies(p, agent));
}

/** True when `id` is a registered panel that belongs to a chat of this kind
 *  (and, given `agent`, applies to it). */
export function panelFits(
  id: PanelId | null | undefined,
  kind: ChatPanelChatKind,
  agent?: ChatPanelAgent | null,
): id is PanelId {
  if (!id) return false;
  const entry = chatPanels.get(id);
  return !!entry && entry.chatKinds.includes(kind) && applies(entry, agent);
}
