/**
 * Extension point `palette.command` — a command in Cmd-K (ADR-107). The
 * search box lists every entry in its commands group; while typing it ranks
 * them by their label and `keywords`.
 *
 * A new command is one `paletteCommands.register({...})` call plus its two
 * i18n keys. The voice assistant item stays hand-wired in CommandPalette.tsx
 * until the separate voice assistant goes (ROADMAP stage 2).
 */
import { Archive, Compass, SquarePen } from "lucide-react";
import { ALL_CHATS_HREF, NEW_CHAT_HREF } from "@/lib/chatLinks";
import { createRegistry } from "./registry";
import type { EntryBase } from "./types";

export interface PaletteCommandContext {
  /** Go to a route and close the box. */
  navigate(href: string): void;
  close(): void;
}

export interface PaletteCommandEntry extends EntryBase {
  /** Extra names the search matches, any language. */
  keywords: readonly string[];
  run(ctx: PaletteCommandContext): void;
}

export const paletteCommands = createRegistry<PaletteCommandEntry>("palette.command");

paletteCommands.register({
  id: "new-chat",
  buildingBlock: "core",
  label: { key: "cockpit.newChat", fallback: "New chat" },
  icon: SquarePen,
  order: 10,
  keywords: ["new chat", "neuer chat"],
  run: ({ navigate }) => navigate(NEW_CHAT_HREF),
});

// The full list (head runs, groups, archives — not rows of the side list).
// Its quiet link left the desktop column on 29.11.2026; this is its door on
// the desktop now.
paletteCommands.register({
  id: "all-chats",
  buildingBlock: "core",
  label: { key: "cockpit.allChats", fallback: "All chats" },
  icon: Archive,
  order: 20,
  keywords: ["all chats", "alle chats", "archive", "archiv", "groups", "gruppen", "heads"],
  run: ({ navigate }) => navigate(ALL_CHATS_HREF),
});

/** `sectionHref("navigation")` — spelled out so this file imports no component module (a test ties the two). */
export const NAV_SETTINGS_HREF = "/settings?section=navigation";

// Settings › Navigation: where a page placed "off" comes back from, and the
// way to the layout for anyone who searches instead of opening Settings.
paletteCommands.register({
  id: "nav-settings",
  buildingBlock: "core",
  label: { key: "settings.navigation.command", fallback: "Customise navigation" },
  icon: Compass,
  order: 30,
  keywords: ["navigation", "menu", "menü", "customise", "customize", "anpassen", "layout"],
  run: ({ navigate }) => navigate(NAV_SETTINGS_HREF),
});
