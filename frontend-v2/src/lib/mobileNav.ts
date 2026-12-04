/**
 * Main navigation helpers (operator decision 2026-11-18, ADR-102 principle
 * 1: "few menus: chat, models, knowledge").
 *
 * The rows themselves are `nav.page` entries (extensionPoints/navPages.ts,
 * ADR-107) placed in main by lib/navLayout.ts; `MainNavRows` renders them in
 * the desktop column and in the phone drawer (ChatDrawer.tsx). Every other
 * page sits on the More page (/more, `morePages`). Frozen pages (nav.ts
 * `FROZEN_ITEMS`) are not offered there at all.
 *
 * Pure data, no React.
 */
import { NAV_ITEMS, type NavItem } from "./nav";
import { morePages, resolveLayout } from "./navLayout";
import { chatUrl } from "./chatHistory";
import type { ChatRef } from "./recentChats";

/** The More page: every page that is not in the main navigation. */
export const MORE_HREF = "/more";

/**
 * Where the Chat row leads: straight into the last chat (its plain URL, no
 * entry marker — no list goes in behind it), else the page's own route.
 * Plain `/sessions` sent an open chat back to the old full-screen list
 * (shell review A2).
 */
export function chatTabHref(recent: ChatRef[], fallback: string): string {
  return recent[0] ? chatUrl(recent[0].kind, recent[0].id) : fallback;
}

export type SheetPages = { usedMost: NavItem[]; others: NavItem[] };

/**
 * The More page's pages as `NavItem`s, for the unmounted legacy
 * `QuickSheet.tsx`. A thin wrapper over `morePages` under the default layout.
 */
export function sheetPages(labelOf: (item: NavItem) => string = (i) => i.label): SheetPages {
  const byHref = new Map(NAV_ITEMS.map((i) => [i.href, i]));
  const item = (href: string) => byHref.get(href)!;
  const { usedMost, others } = morePages(resolveLayout(undefined), (p) => labelOf(item(p.href)));
  return { usedMost: usedMost.map((p) => item(p.href)), others: others.map((p) => item(p.href)) };
}
