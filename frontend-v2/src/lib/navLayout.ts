/**
 * The main navigation and the More page, derived from the `nav.page`
 * registry (ADR-107). Pure functions, no React.
 *
 * `resolveLayout` turns a stored layout (from PR C2 on: the user's choice in
 * Settings › Navigation) into main rows / More / off. Until then every caller
 * passes `undefined` and gets the default: the pages with
 * `defaultPlacement: "main"` (Chat · Models · Knowledge) in main, all others
 * on More.
 */
import { navPages, type NavPageEntry } from "@/extensionPoints/navPages";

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
 * Rules, in this order: (1) not a v1 layout → default; (2) unknown ids and
 * duplicates are dropped (first occurrence wins, main before more before
 * off); (3) pages missing from all three take their `defaultPlacement`,
 * appended in registry order (a missing
 * `required` page goes to the front of main); (4) a `required` page outside main goes to the
 * front of main, a `hideable: false` page in off goes to More; (5) main
 * longer than MAIN_MAX → the surplus non-required pages go to the front of More.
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
