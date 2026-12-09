/**
 * Navigation model — what stays outside the `nav.page` registry.
 *
 * The pages with a menu entry are entries of the `nav.page` registry
 * (extensionPoints/navPages.ts, ADR-107); the mounted menus (main rows,
 * More, Cmd-K) read that registry through lib/navLayout.ts. A new page is one
 * `navPages.register()` call — nothing here changes for it.
 *
 * This file keeps only the two kinds of route that are deliberately not
 * entries: the chrome item Settings and the frozen pages.
 *
 * Pure data + pure functions — no React, no store.
 * Tested in __tests__/nav.test.ts.
 */
import { Building2, Repeat, type LucideIcon } from "lucide-react";

export type FrozenItem = {
  href: string;
  icon: LucideIcon;
  /** Fallback label; a caller renders t(`nav.${labelKey}`). */
  label: string;
  labelKey: string;
};

/**
 * Frozen pages — Etappe 2 "clean up" (ADR-102 §3; page counter 28.09.–19.11.:
 * Office 5 views / 0 in the last 14 days, Loops 4 / 0, last loop round 07.07.).
 * They left every menu (main navigation, More, Cmd-K, Settings › Navigation),
 * but nothing was deleted: the route still opens the page, read-only, and
 * creating a loop is refused by the API (410 "frozen"). Way back: register
 * the page in the `nav.page` registry again.
 */
export const FROZEN_ITEMS: FrozenItem[] = [
  { href: "/office", icon: Building2, label: "Office", labelKey: "office" },
  { href: "/loops", icon: Repeat, label: "Loops", labelKey: "loops" },
];

/** True for a frozen page and its sub-routes (not for "/loopsy"). */
export function isFrozenRoute(pathname: string): boolean {
  return FROZEN_ITEMS.some((i) => pathname === i.href || pathname.startsWith(`${i.href}/`));
}

/**
 * Chrome-level destinations: reachable from the shell itself (the Settings
 * row under the main rows), not a `nav.page` entry. Settings is never offered
 * in Settings › Navigation, so nobody can hide the page that undoes a layout.
 */
export const CHROME_ITEMS: string[] = ["/settings"];
