/**
 * Index of every extension point registry (ADR-107 §2.8).
 *
 * Imported only by overview pages and tests, because it pulls in every
 * registry. A test (`__tests__/index.test.ts`) fails when a file in this
 * directory calls `createRegistry(` and its registry is not listed here.
 */
import { BUILDING_BLOCKS } from "./buildingBlocks";
import { chatCards } from "./chatCards";
import { chatEvents } from "./chatEvents";
import { chatPanels } from "./chatPanels";
import { navPages } from "./navPages";
import { paletteCommands } from "./paletteCommands";
import type { Registry } from "./registry";
import type { EntryBase, Label } from "./types";

export interface ExtensionPointInfo {
  /** The extension point id, e.g. "chat.panel" (same as `registry.id`). */
  id: string;
  label: Label;
  registry: Registry<EntryBase>;
  /** File in this directory that creates the registry. */
  file: string;
}

export const EXTENSION_POINTS: readonly ExtensionPointInfo[] = [
  {
    id: chatPanels.id,
    label: { key: "buildingBlocks.points.chatPanel", fallback: "Side panels next to the chat" },
    registry: chatPanels,
    file: "chatPanels.tsx",
  },
  {
    id: chatCards.id,
    label: { key: "buildingBlocks.points.chatCard", fallback: "Special rows in the chat" },
    registry: chatCards,
    file: "chatCards.tsx",
  },
  {
    id: chatEvents.id,
    label: { key: "buildingBlocks.points.chatEvent", fallback: "How a chat row is drawn" },
    registry: chatEvents,
    file: "chatEvents.tsx",
  },
  {
    id: navPages.id,
    label: { key: "buildingBlocks.points.navPage", fallback: "Pages with a menu entry" },
    registry: navPages,
    file: "navPages.ts",
  },
  {
    id: paletteCommands.id,
    label: { key: "buildingBlocks.points.paletteCommand", fallback: "Commands in the search (Cmd-K)" },
    registry: paletteCommands,
    file: "paletteCommands.ts",
  },
];

export { BUILDING_BLOCKS };
