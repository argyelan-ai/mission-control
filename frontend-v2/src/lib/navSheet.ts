/**
 * The phone menu sheet (operator template 24.12.2026): every page of the
 * `nav.page` register in one sheet, read through the user's layout — the
 * rarer pages on top, the main pages below at the thumb. No list of its
 * own: what More would list is what the top shows (`morePages`), what is in
 * main is what the bottom shows.
 */
import type { NavPageEntry } from "@/extensionPoints/navPages";
import { morePages, type ResolvedNavLayout } from "@/lib/navLayout";

import { CHATS_HREF } from "@/lib/chatHistory";
export { CHATS_HREF };

export type SheetPages = { rare: NavPageEntry[]; main: NavPageEntry[] };

export function sheetPages(layout: ResolvedNavLayout, labelOf: (p: NavPageEntry) => string): SheetPages {
  const { usedMost, others } = morePages(layout, labelOf);
  return { rare: [...usedMost, ...others], main: [...layout.main] };
}

/** Where a sheet row leads. The chat entry is the chats list on the phone. */
export function sheetHref(page: NavPageEntry): string {
  return page.menu?.hrefFrom === "lastChat" ? CHATS_HREF : page.href;
}

/** The sheet's top part: the pages placed in More that are ranked for it
 *  (`sheetRank`), in rank order — also one linked on another page's landing
 *  (Skills on Knowledge): the template shows it here. Every other page of
 *  More (`rare`) is behind the sheet's "More" row. */
export function sheetSplit(
  rare: readonly NavPageEntry[],
  inMore: readonly NavPageEntry[] = rare,
): { top: NavPageEntry[]; behindMore: NavPageEntry[] } {
  const top = inMore.filter((p) => p.sheetRank !== undefined).sort((a, b) => (a.sheetRank ?? 0) - (b.sheetRank ?? 0));
  return { top, behindMore: rare.filter((p) => p.sheetRank === undefined) };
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
