/**
 * The phone's overview (`/chats`, operator picture 25.12.2026
 * `navigation/eine-uebersicht/2.png`): above the chats stand the ways — the
 * user's main pages after Chat as rows (the overview IS the chats), then
 * More, which unfolds the remaining pages in place. Every page comes from the
 * `nav.page` register through the user's layout; there is no list of its own
 * here. The rows are drawn by `MainNavRows` (`phone`), the same part as the
 * desktop column.
 *
 * What More unfolds, in this order: the pages of More ranked for it
 * (`sheetRank`, also one linked on a main page's landing — Skills on
 * Knowledge), then every other page of the More page (`morePages`: used most,
 * then by name). Settings and Jarvis stand fixed at the overview's bottom.
 */
import type { NavPageEntry } from "@/extensionPoints/navPages";
import { morePages, type ResolvedNavLayout } from "@/lib/navLayout";

import { CHATS_HREF } from "@/lib/chatHistory";
export { CHATS_HREF };

/** The pages the overview's More unfolds, in order, each once. */
export function moreFold(layout: ResolvedNavLayout, labelOf: (p: NavPageEntry) => string): NavPageEntry[] {
  const ranked = layout.more.filter((p) => p.sheetRank !== undefined).sort((a, b) => (a.sheetRank ?? 0) - (b.sheetRank ?? 0));
  const { usedMost, others } = morePages(layout, labelOf);
  return [...ranked, ...[...usedMost, ...others].filter((p) => p.sheetRank === undefined)];
}

/** The page a path is on (longest href that matches), as its label; null
 *  when no page of the register owns the path. */
export function pageTitleFor(
  pathname: string,
  pages: readonly NavPageEntry[],
  labelOf: (p: NavPageEntry) => string,
): string | null {
  let best: NavPageEntry | null = null;
  for (const p of pages) {
    const hit = p.href === "/" ? pathname === "/" : pathname === p.href || pathname.startsWith(`${p.href}/`);
    if (hit && (!best || p.href.length > best.href.length)) best = p;
  }
  return best ? labelOf(best) : null;
}
