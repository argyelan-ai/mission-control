/**
 * Navigation model — Shell v4 „Eine Spalte".
 *
 * What the shell can navigate to. The pages themselves are entries of the
 * `nav.page` registry (extensionPoints/navPages.ts, ADR-107); the mounted
 * menus (main rows, More, Cmd-K) read that registry through lib/navLayout.ts.
 * This file keeps the flat `NAV_ITEMS` (derived) and the grouping `NAV_TREE`,
 * which only the unmounted legacy `Sidebar.tsx` reads; a test keeps every
 * flat page in exactly one group.
 *
 * Pure data + pure functions — no React, no store. Labels are i18n keys under
 * the "nav" namespace; the components resolve them with useTranslations.
 * Tested in __tests__/nav.test.ts.
 */
import {
  FolderKanban,
  Settings,
  Building2,
  Repeat,
  Compass,
  Library,
  Clapperboard,
  Cpu,
  type LucideIcon,
} from "lucide-react";
import { navPages } from "@/extensionPoints/navPages";

export type NavItem = {
  href: string;
  icon: LucideIcon;
  /** Fallback label; the shell renders t(labelKey) and falls back to this. */
  label: string;
  labelKey: string;
  /**
   * Place in the phone menu's "Used most" list (⊕ sheet › Pages), 1 = first.
   * Unranked pages fall under "Others". Ranking from the page counter
   * (#692, 28.09.–02.10.2026): Runtimes 20 · Agents 6 · Insights 3 · Memory 1.
   */
  phoneRank?: number;
};

export type NavGroup = {
  key: string;
  icon: LucideIcon;
  label: string;
  /** Caps section label (pre-v4 group headings; kept for the translations). */
  labelKey: string;
  /** Sentence-case label for the sidebar's clickable group row. */
  rowLabelKey: string;
  children: NavItem[];
};

/**
 * Every destination the shell knows, flat: the `nav.page` registry
 * (extensionPoints/navPages.ts, ADR-107) plus the chrome item Settings.
 * Derived, never a second list — a page registered there appears here; a
 * switched-off vertical (Benchmark) does not.
 */
export const NAV_ITEMS: NavItem[] = [
  ...navPages.all().map((p) => ({
    href: p.href,
    icon: p.icon,
    label: p.label.fallback,
    // NavItem keys are relative to the "nav" namespace.
    labelKey: p.label.key.replace(/^nav\./, ""),
    ...(p.phoneRank !== undefined ? { phoneRank: p.phoneRank } : {}),
  })),
  { href: "/settings", icon: Settings, label: "Settings", labelKey: "settings" },
];

/**
 * Frozen pages — Etappe 2 "clean up" (ADR-102 §3; page counter 28.09.–19.11.:
 * Office 5 views / 0 in the last 14 days, Loops 4 / 0, last loop round 07.07.).
 * They left every menu (sidebar, command palette, Settings › More), but nothing
 * was deleted: the route still opens the page, read-only, and creating a loop
 * is refused by the API (410 "frozen"). Way back: move the entry into
 * the `nav.page` registry and its group in NAV_TREE again.
 */
export const FROZEN_ITEMS: NavItem[] = [
  { href: "/office", icon: Building2, label: "Office", labelKey: "office" },
  { href: "/loops", icon: Repeat, label: "Loops", labelKey: "loops" },
];

/** True for a frozen page and its sub-routes (not for "/loopsy"). */
export function isFrozenRoute(pathname: string): boolean {
  return FROZEN_ITEMS.some((i) => pathname === i.href || pathname.startsWith(`${i.href}/`));
}

const byHref = new Map(NAV_ITEMS.map((i) => [i.href, i]));

/** Look a destination up by route. */
export function navItem(href: string): NavItem | undefined {
  return byHref.get(href);
}

const pick = (hrefs: string[]): NavItem[] =>
  hrefs.map((h) => byHref.get(h)).filter((i): i is NavItem => !!i);

/**
 * The nestable tree. Groups collapse into a single sidebar row that expands
 * in place — the reason 19 rows fit in far fewer without hiding anything.
 * Group keys and labelKeys match the pre-v4 NAV_GROUPS, so the existing
 * translations keep working.
 */
export const NAV_TREE: NavGroup[] = [
  {
    key: "overview",
    icon: Compass,
    label: "OVERVIEW",
    labelKey: "groupOverview",
    rowLabelKey: "navGroupOverview",
    children: pick(["/home", "/insights"]),
  },
  {
    key: "work",
    icon: FolderKanban,
    label: "WORK",
    labelKey: "groupWork",
    rowLabelKey: "navGroupWork",
    children: pick(["/tasks", "/inbox", "/sessions", "/agents"]),
  },
  {
    key: "knowledge",
    icon: Library,
    label: "KNOWLEDGE",
    labelKey: "groupKnowledge",
    rowLabelKey: "navGroupKnowledge",
    children: pick(["/knowledge", "/memory", "/files", "/repos", "/skills"]),
  },
  {
    key: "studio",
    icon: Clapperboard,
    label: "STUDIO",
    labelKey: "groupStudio",
    rowLabelKey: "navGroupStudio",
    children: pick(["/bench"]),
  },
  {
    key: "system",
    icon: Cpu,
    label: "SYSTEM",
    labelKey: "groupSystem",
    rowLabelKey: "navGroupSystem",
    children: pick(["/runtimes", "/schedule"]),
  },
];

/**
 * Chrome-level destinations: reachable from the shell's user area rather than
 * from a navigation group. Settings is account-level, not a place you work —
 * listing it in a group as well would put the same gear in the column twice.
 * Still part of NAV_ITEMS, so the palette and deep links find it.
 */
export const CHROME_ITEMS: string[] = ["/settings"];

/** Startbelegung — overridable per user, persisted in the app store. */
export const DEFAULT_PINS: string[] = [
  "/home",
  "/tasks",
  "/sessions",
  "/agents",
  "/inbox",
  "/memory",
];

export type ResolvedNav = {
  /** Pinned leaves, in the user's order. Unknown routes are dropped. */
  pinned: NavItem[];
  /** Groups minus everything already pinned. Emptied groups disappear. */
  groups: NavGroup[];
};

/**
 * Split the tree into "pinned rows" and "the rest, still grouped".
 * A pinned destination never appears twice.
 *
 * A missing pin list is treated as "nothing pinned" rather than an error:
 * state persisted by an older build carries no pinnedNav, and callers should
 * get the full tree instead of a crash.
 */
export function resolveNav(pins: string[] | undefined | null): ResolvedNav {
  const pinned = (pins ?? [])
    .map((href) => byHref.get(href))
    .filter((i): i is NavItem => !!i);

  const pinnedHrefs = new Set(pinned.map((i) => i.href));

  const groups = NAV_TREE.map((g) => ({
    ...g,
    children: g.children.filter((c) => !pinnedHrefs.has(c.href)),
  })).filter((g) => g.children.length > 0);

  return { pinned, groups };
}

/** True when `href` is the route currently shown. Root only matches exactly. */
export function isActiveRoute(href: string, pathname: string): boolean {
  return href === "/" ? pathname === "/" : pathname.startsWith(href);
}

/** The group a route lives in — used to auto-open the right group on load. */
export function groupKeyFor(href: string): string | undefined {
  return NAV_TREE.find((g) => g.children.some((c) => c.href === href))?.key;
}
