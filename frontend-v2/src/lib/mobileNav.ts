/**
 * Main navigation helpers (operator decision 2026-11-18, ADR-102 principle
 * 1: "few menus: chat, models, knowledge").
 *
 * The rows themselves are `nav.page` entries (extensionPoints/navPages.ts,
 * ADR-107) placed in main by lib/navLayout.ts — the default, or the user's
 * layout from Settings › Navigation (hooks/useNavLayout.ts); `MainNavRows`
 * renders them in the desktop column and in the phone drawer (ChatDrawer.tsx).
 * The pages placed under More sit on the More page (/more, `morePages`).
 * Frozen pages (nav.ts `FROZEN_ITEMS`) are not offered anywhere.
 *
 * Pure data, no React.
 */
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
