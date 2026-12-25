/**
 * The numbers in the navigation. Each row carries only what waits on the
 * person behind THAT row (lead review 24.12.2026: the Chats row said "2" while
 * its list held one quiet chat — it counted the inbox and failed journey runs):
 *
 *   waiting      — Chats: the rows of the chat list's "Needs you" section
 *   olderWaiting — Older chats: what waits among the chats the core list leaves out
 *   inbox        — Inbox: its "For you" plus failed journey runs (the inbox tab's sum)
 */
import { liftWaiting } from "./chatList";

export type NavBadgeKind = "waiting" | "olderWaiting" | "inbox";
export type NavBadgeCounts = Record<NavBadgeKind, number>;

type Keyed = { key: string };
type Sections = { waiting: Keyed[]; today: Keyed[]; earlier: Keyed[] };

/** The number on the Chats row: the length of the list's "Needs you" group.
 *  It is that group — `liftWaiting` is the function the list draws it with —
 *  so the badge, the group and (through the menu) the dot always agree. */
export function needsYouCount(sections: Sections, live: ReadonlyMap<string, unknown>): number {
  // The list's own sections still hold the pinned rows in Today / Earlier
  // (only the list's view splits them off, after the same lift).
  const view = { waiting: sections.waiting, pinned: [], today: sections.today, earlier: sections.earlier };
  return liftWaiting(view, live as ReadonlyMap<string, string | null>).waiting.length;
}

export function navBadgeCount(kind: NavBadgeKind | undefined, counts: NavBadgeCounts): number {
  return kind ? counts[kind] : 0;
}

/** The More row stands for the pages behind it: their numbers add up there. */
export function behindMoreCount(pages: readonly { menu?: { badge?: NavBadgeKind } }[], counts: NavBadgeCounts): number {
  return pages.reduce((n, p) => n + navBadgeCount(p.menu?.badge, counts), 0);
}

/** The menu button's dot: what the menu can show as a number — the sum of the
 *  badges of the pages it lists (main and More). A number the menu does not
 *  draw (a page the user switched off) never lights the dot. */
export function menuDotCount(
  layout: { main: readonly { menu?: { badge?: NavBadgeKind } }[]; more: readonly { menu?: { badge?: NavBadgeKind } }[] },
  counts: NavBadgeCounts,
): number {
  return behindMoreCount([...layout.main, ...layout.more], counts);
}
