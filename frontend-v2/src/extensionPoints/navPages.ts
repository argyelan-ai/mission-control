/**
 * Extension point `nav.page` — a page with a menu entry (ADR-107). One
 * registry feeds every menu surface: the main rows (desktop column,
 * `MainNavRows`; on the phone the overview's ways and its More), the
 * More page (`MorePagesSection`), the pages group in Cmd-K (`CommandPalette`)
 * and `NAV_ITEMS` in lib/nav.ts.
 *
 * A new page is one `navPages.register({...})` call plus its two i18n keys.
 * Not entries: Settings (chrome, `CHROME_ITEMS`), the frozen pages
 * (`FROZEN_ITEMS`) and the More page itself.
 *
 * Pure data: imports only lucide and the registry core — lib/nav.ts imports
 * this file, never the other way round.
 */
import type { NavBadgeKind } from "@/lib/navBadges";
import {
  Bot,
  BookOpen,
  Brain,
  Calendar,
  FlaskConical,
  FolderGit2,
  FolderKanban,
  FolderOpen,
  Gauge,
  History,
  Home,
  Inbox,
  MessageSquare,
  MessageSquareCode,
  Puzzle,
  Server,
  TrendingUp,
  type LucideIcon,
} from "lucide-react";
import { createRegistry } from "./registry";
import type { EntryBase, Label } from "./types";

export type NavPlacement = "main" | "more" | "off";

export interface NavPageEntry extends EntryBase {
  /** An existing app route. */
  href: string;
  /** Where the page stands until the user places it (Settings › Navigation).
   *  "off": in no menu by default — the route and Cmd-K still reach it. */
  defaultPlacement: NavPlacement;
  /** May be moved, never placed in "more" or "off" (Chat). */
  required?: boolean;
  /** May be "main" or "more", never "off" (Inbox: the approvals live there). */
  hideable?: false;
  /** How the page looks as a main-navigation row when that differs from the page. */
  menu?: { label?: Label; icon?: LucideIcon; hrefFrom?: "lastChat"; badge?: NavBadgeKind };
  /** Further route prefixes that light this row when no main row matches by its own href ("/" = exact). */
  alsoActiveFor?: readonly string[];
  /** This page is linked on another page's landing; More does not repeat it while that page is in main. */
  landing?: string;
  /** Place in More's "Used most" group (from measured page views, #692), 1 = first. */
  phoneRank?: number;
  /** Place at the top of what the phone overview's More unfolds
   *  (lib/navSheet.ts `moreFold`), 1 = first; the other pages of More follow. */
  sheetRank?: number;
  /** Extra search words for Cmd-K, any language. */
  keywords?: readonly string[];
}

export const navPages = createRegistry<NavPageEntry>("nav.page");

// `order` is the position in every list that shows all pages (Cmd-K) and,
// among the default main rows, their order (Chat · Models · Knowledge).
// It follows the earlier grouped sidebar (overview, work, knowledge, studio,
// system), with Models placed just before Knowledge.
const page = (e: Omit<NavPageEntry, "buildingBlock"> & { buildingBlock?: string }) =>
  navPages.register({ buildingBlock: "core", ...e });

page({ id: "home", href: "/home", label: { key: "nav.home", fallback: "Home" }, icon: Home, order: 10, defaultPlacement: "more" });
page({
  id: "insights",
  sheetRank: 5,
  href: "/insights",
  label: { key: "nav.insights", fallback: "Insights" },
  icon: TrendingUp,
  order: 20,
  defaultPlacement: "more",
  phoneRank: 3,
});
page({ id: "tasks", href: "/tasks", label: { key: "nav.tasks", fallback: "Tasks" }, icon: FolderKanban, order: 30, defaultPlacement: "more" });
page({
  id: "inbox",
  href: "/inbox",
  label: { key: "nav.inbox", fallback: "Inbox" },
  icon: Inbox,
  order: 40,
  defaultPlacement: "more",
  hideable: false,
  // Its own number (For you + failed journeys) — never on the Chats row.
  menu: { badge: "inbox" },
});
page({
  id: "chat",
  href: "/sessions",
  label: { key: "nav.sessions", fallback: "Sessions" },
  icon: MessageSquareCode,
  order: 50,
  defaultPlacement: "main",
  required: true,
  menu: { label: { key: "cockpit.tabChat", fallback: "Chat" }, icon: MessageSquare, hrefFrom: "lastChat", badge: "waiting" },
  // `/chat`: one chat in the new chat view (lib/chatDoor.ts).
  alsoActiveFor: ["/", "/chat"],
});
// The one place for the chats that were before the chat core (an agent's one
// endless chat, groups, head runs). Its number is what waits there — the
// Chat row counts only what its own list shows. Not listed in More while
// the chat core is off? It is: on another installation these ARE the chats.
page({
  id: "older-chats",
  href: "/older-chats",
  label: { key: "nav.olderChats", fallback: "Older chats" },
  icon: History,
  order: 55,
  defaultPlacement: "more",
  menu: { badge: "olderWaiting" },
  keywords: ["old", "groups", "archive", "history"],
});
page({
  id: "agents",
  sheetRank: 1,
  href: "/agents",
  label: { key: "nav.agents", fallback: "Agents" },
  icon: Bot,
  order: 60,
  defaultPlacement: "more",
  phoneRank: 2,
});
page({
  id: "memory",
  href: "/memory",
  label: { key: "nav.memory", fallback: "Memory" },
  icon: Brain,
  order: 70,
  defaultPlacement: "more",
  landing: "knowledge",
  phoneRank: 4,
});
page({ id: "files", href: "/files", label: { key: "nav.files", fallback: "Files" }, icon: FolderOpen, order: 80, defaultPlacement: "more", sheetRank: 4 });
page({ id: "repos", href: "/repos", label: { key: "nav.repos", fallback: "Repos" }, icon: FolderGit2, order: 90, defaultPlacement: "more" });
page({
  id: "models",
  href: "/runtimes",
  label: { key: "nav.runtimes", fallback: "Runtimes" },
  icon: Server,
  order: 100,
  defaultPlacement: "main",
  menu: { label: { key: "cockpit.tabModels", fallback: "Models" }, icon: Gauge },
  alsoActiveFor: ["/bench"],
  phoneRank: 1,
});
page({
  id: "knowledge",
  href: "/knowledge",
  label: { key: "nav.knowledge", fallback: "Knowledge" },
  icon: BookOpen,
  order: 110,
  defaultPlacement: "main",
  menu: { label: { key: "cockpit.tabKnowledge", fallback: "Knowledge" } },
  alsoActiveFor: ["/memory", "/skills"],
});
page({
  id: "skills",
  sheetRank: 3,
  href: "/skills",
  label: { key: "nav.skills", fallback: "Skills" },
  icon: Puzzle,
  order: 120,
  defaultPlacement: "more",
  landing: "knowledge",
});
// Benchmark Studio vertical — strippable: with the flag off the building
// block is disabled and this entry is skipped (no dead link anywhere).
// In no menu by default (operator decision 25.12.2026): a tool for
// measuring runtimes, not a daily way; Cmd-K, the direct link and a
// runtime's bench card reach it, and Settings › Navigation can place it.
page({
  id: "bench",
  buildingBlock: "bench-studio",
  href: "/bench",
  label: { key: "nav.bench", fallback: "Benchmark" },
  icon: FlaskConical,
  order: 130,
  defaultPlacement: "off",
});
page({
  id: "schedule",
  sheetRank: 2,
  href: "/schedule",
  label: { key: "nav.schedule", fallback: "Schedule" },
  icon: Calendar,
  order: 140,
  defaultPlacement: "more",
});
