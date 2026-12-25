/**
 * The main navigation and the More page, derived from the `nav.page`
 * registry (ADR-107). Pure functions, no React.
 *
 * `resolveLayout` turns a stored layout — the user's choice in Settings ›
 * Navigation, user setting `nav.layout` (hooks/useNavLayout.ts) — into main
 * rows / More / off. Nothing stored (or anything unreadable) gives the
 * default: the pages with `defaultPlacement: "main"` (Chat · Models ·
 * Knowledge) in main, all others on More.
 *
 * The mutators (`setPlacement`, `moveInMain`, `reorderMain`) take whatever is
 * stored, repair it through `resolveLayout` first and return a complete,
 * clean layout; a move the rules forbid returns that clean layout unchanged.
 */
import { navPages, type NavPageEntry, type NavPlacement } from "@/extensionPoints/navPages";

export type StoredNavLayout = { v: 1; main: string[]; more: string[]; off: string[] };
export type ResolvedNavLayout = { main: NavPageEntry[]; more: NavPageEntry[]; off: NavPageEntry[] };

/** At most this many rows in the main navigation (operator decision 04.12.2026; More and Settings do not count). */
export const MAIN_MAX = 6;

export const DEFAULT_LAYOUT: StoredNavLayout = { v: 1, main: [], more: [], off: [] };

function isStored(x: unknown): x is StoredNavLayout {
  if (!x || typeof x !== "object") return false;
  const l = x as Record<string, unknown>;
  return l.v === 1 && ["main", "more", "off"].every((k) => l[k] === undefined || Array.isArray(l[k]));
}

/**
 * Rules, in this order:
 * 1. not a v1 layout → default;
 * 2. unknown ids and duplicates are dropped (first occurrence wins, main
 *    before more before off);
 * 3. pages missing from all three take their `defaultPlacement`, appended in
 *    registry order (a missing `required` page goes to the front of main);
 * 4. a `required` page outside main goes to the front of main, a
 *    `hideable: false` page in off goes to More;
 * 5. main longer than MAIN_MAX → the surplus non-required pages go to the
 *    front of More.
 */
export function resolveLayout(stored: unknown, pages: readonly NavPageEntry[] = navPages.all()): ResolvedNavLayout {
  const s: StoredNavLayout = isStored(stored) ? stored : DEFAULT_LAYOUT;
  const byId = new Map(pages.map((p) => [p.id, p]));
  const seen = new Set<string>();
  const take = (list: unknown[] | undefined) =>
    (list ?? []).flatMap((id) => {
      const p = typeof id === "string" ? byId.get(id) : undefined;
      if (!p || seen.has(p.id)) return [];
      seen.add(p.id);
      return [p];
    });
  let main = take(s.main);
  let more = take(s.more);
  let off = take(s.off);

  for (const p of pages) {
    if (seen.has(p.id)) continue;
    if (p.required) main.unshift(p);
    else (p.defaultPlacement === "main" ? main : more).push(p);
  }

  const misplaced = [...more, ...off].filter((p) => p.required);
  if (misplaced.length) {
    more = more.filter((p) => !p.required);
    off = off.filter((p) => !p.required);
    main = [...misplaced, ...main];
  }
  const unhideable = off.filter((p) => p.hideable === false);
  if (unhideable.length) {
    off = off.filter((p) => p.hideable !== false);
    more = [...more, ...unhideable];
  }

  if (main.length > MAIN_MAX) {
    const keep: NavPageEntry[] = [];
    const surplus: NavPageEntry[] = [];
    const requiredCount = main.filter((p) => p.required).length;
    let room = MAIN_MAX - requiredCount;
    for (const p of main) {
      if (p.required) keep.push(p);
      else if (room > 0) {
        keep.push(p);
        room -= 1;
      } else surplus.push(p);
    }
    main = keep;
    more = [...surplus, ...more];
  }
  return { main, more, off };
}

/** "Older chats" is offered only while the chat core runs and something is in
 *  it: without that the entry is left out of the menus. */
export function withoutEmptyOlder(layout: ResolvedNavLayout, hasOlder: boolean): ResolvedNavLayout {
  if (hasOlder) return layout;
  const drop = (list: NavPageEntry[]) => list.filter((p) => p.id !== "older-chats");
  return { main: drop(layout.main), more: drop(layout.more), off: layout.off };
}

const matches = (prefix: string, pathname: string) => (prefix === "/" ? pathname === "/" : pathname.startsWith(prefix));

/**
 * The main row lit for a route: the row whose own href is the longest
 * prefix of the path; else the first row that names the path in
 * `alsoActiveFor`; else `null` (a page reached via More).
 */
export function activeMainId(pathname: string, main: readonly NavPageEntry[]): string | null {
  let best: NavPageEntry | null = null;
  for (const p of main) {
    if (matches(p.href, pathname) && (!best || p.href.length > best.href.length)) best = p;
  }
  if (best) return best.id;
  return main.find((p) => p.alsoActiveFor?.some((a) => matches(a, pathname)))?.id ?? null;
}

export type MorePages = { usedMost: NavPageEntry[]; others: NavPageEntry[] };

/**
 * The More page (/more): the pages placed in More, minus those linked on
 * the landing of a page that is in main (Memory and Skills on Knowledge are
 * not offered a second time). Benchmark lights the Models row but has no
 * `landing`: Models links to it only from a runtime's bench card, which is
 * not always shown — More is its one sure way in on the phone.
 *
 * "Used most" = pages with a `phoneRank`, in rank order; "Others" = the
 * rest, alphabetical by `labelOf` (the caller passes the translated label).
 */
export function morePages(layout: ResolvedNavLayout, labelOf: (p: NavPageEntry) => string): MorePages {
  const inMain = new Set(layout.main.map((p) => p.id));
  const pages = layout.more.filter((p) => !(p.landing && inMain.has(p.landing)));
  const usedMost = pages
    .filter((p) => p.phoneRank !== undefined)
    .sort((a, b) => (a.phoneRank ?? 0) - (b.phoneRank ?? 0));
  const others = pages
    .filter((p) => p.phoneRank === undefined)
    .sort((a, b) => labelOf(a).localeCompare(labelOf(b)));
  return { usedMost, others };
}

const ids = (list: readonly NavPageEntry[]) => list.map((p) => p.id);

/** The resolved layout as a complete stored value (every known page in exactly one list). */
export function toStored(l: ResolvedNavLayout): StoredNavLayout {
  return { v: 1, main: ids(l.main), more: ids(l.more), off: ids(l.off) };
}

/** Where a page stands now, or `null` for an unknown id. */
export function placementOf(l: ResolvedNavLayout, id: string): NavPlacement | null {
  if (l.main.some((p) => p.id === id)) return "main";
  if (l.more.some((p) => p.id === id)) return "more";
  if (l.off.some((p) => p.id === id)) return "off";
  return null;
}

/**
 * Whether a page may go to `to`: Chat (`required`) never leaves main, Inbox
 * (`hideable: false`) is never off, and main takes no seventh page.
 */
export function canPlace(l: ResolvedNavLayout, page: NavPageEntry, to: NavPlacement): boolean {
  if (page.required && to !== "main") return false;
  if (page.hideable === false && to === "off") return false;
  if (to === "main" && placementOf(l, page.id) !== "main" && l.main.length >= MAIN_MAX) return false;
  return true;
}

/** Put one page into main (at the end), More or off. */
export function setPlacement(
  stored: unknown,
  id: string,
  to: NavPlacement,
  pages: readonly NavPageEntry[] = navPages.all(),
): StoredNavLayout {
  const l = resolveLayout(stored, pages);
  const clean = toStored(l);
  const page = pages.find((p) => p.id === id);
  if (!page || placementOf(l, id) === to || !canPlace(l, page, to)) return clean;
  const drop = (list: string[]) => list.filter((x) => x !== id);
  const next: StoredNavLayout = { v: 1, main: drop(clean.main), more: drop(clean.more), off: drop(clean.off) };
  next[to].push(id);
  return next;
}

/** Move a main row one step up (-1) or down (+1); at either end nothing moves. */
export function moveInMain(
  stored: unknown,
  id: string,
  delta: -1 | 1,
  pages: readonly NavPageEntry[] = navPages.all(),
): StoredNavLayout {
  const clean = toStored(resolveLayout(stored, pages));
  const i = clean.main.indexOf(id);
  const j = i + delta;
  if (i < 0 || j < 0 || j >= clean.main.length) return clean;
  const main = [...clean.main];
  [main[i], main[j]] = [main[j], main[i]];
  return { ...clean, main };
}

/** A new order for the main rows (drag). Anything but a reordering of the same rows is ignored. */
export function reorderMain(
  stored: unknown,
  order: readonly string[],
  pages: readonly NavPageEntry[] = navPages.all(),
): StoredNavLayout {
  const clean = toStored(resolveLayout(stored, pages));
  const same = order.length === clean.main.length && [...order].sort().join() === [...clean.main].sort().join();
  return same ? { ...clean, main: [...order] } : clean;
}

/** True when the More page would list nothing (every page outside main is off or sits on a landing). */
export function moreIsEmpty(l: ResolvedNavLayout): boolean {
  const { usedMost, others } = morePages(l, (p) => p.id);
  return usedMost.length + others.length === 0;
}
