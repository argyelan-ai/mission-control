import { describe, expect, it } from "vitest";
import { liftWaiting } from "@/lib/chatList";
import { behindMoreCount, menuDotCount, navBadgeCount, needsYouCount, type NavBadgeCounts } from "@/lib/navBadges";

const row = (key: string) => ({ key });

describe("needsYouCount — the number on the Chats row", () => {
  it("counts the chats in the list's Needs you section", () => {
    expect(needsYouCount({ waiting: [row("a"), row("b")], today: [row("c")], earlier: [] }, new Map())).toBe(2);
  });

  it("is 0 while nothing in the list waits (one quiet chat)", () => {
    expect(needsYouCount({ waiting: [], today: [row("c")], earlier: [] }, new Map())).toBe(0);
  });

  it("counts a chat the live list says asks, as the list lifts it", () => {
    const live = new Map([["c", "2026-12-24T10:00:00Z"]]);
    expect(needsYouCount({ waiting: [], today: [row("c")], earlier: [row("d")] }, live)).toBe(1);
  });

  it("counts a waiting chat once when the live list names it too", () => {
    const live = new Map([["a", null]]);
    expect(needsYouCount({ waiting: [row("a")], today: [], earlier: [] }, live)).toBe(1);
  });

  it("ignores a live key that is not a row of the list", () => {
    expect(needsYouCount({ waiting: [], today: [], earlier: [] }, new Map([["gone", null]]))).toBe(0);
  });
});

const counts: NavBadgeCounts = { waiting: 1, olderWaiting: 3, inbox: 2 };

describe("navBadgeCount — each row carries only its own number", () => {
  it("gives each kind its own count", () => {
    expect(navBadgeCount("waiting", counts)).toBe(1);
    expect(navBadgeCount("olderWaiting", counts)).toBe(3);
    expect(navBadgeCount("inbox", counts)).toBe(2);
  });

  it("is 0 for a page without a badge", () => {
    expect(navBadgeCount(undefined, counts)).toBe(0);
  });
});

describe("behindMoreCount — the More row adds up what waits behind it", () => {
  it("sums the badges of the pages only More leads to", () => {
    const pages = [{ menu: { badge: "inbox" as const } }, { menu: undefined }, { menu: { badge: "olderWaiting" as const } }];
    expect(behindMoreCount(pages, counts)).toBe(5);
  });

  it("is 0 when nothing behind More has a number", () => {
    expect(behindMoreCount([{ menu: undefined }], counts)).toBe(0);
  });
});

describe("one count for the badge, the Needs you group and the menu dot", () => {
  const full = (key: string) => ({ key, kind: "agent" as const, id: key, title: key, at: null, state: "idle" as const, href: "/" });
  const view = { waiting: [full("w")], pinned: [], today: [full("t"), full("q"), full("p")], earlier: [full("e")] };
  const live = new Map<string, string | null>([["p", null], ["e", "2026-12-24T10:00:00Z"], ["w", null]]);

  it("the badge is the length of the group the list draws", () => {
    expect(needsYouCount(view, live)).toBe(liftWaiting(view, live).waiting.length);
    expect(needsYouCount(view, live)).toBe(3);
  });

  it("the dot adds up only the numbers of pages the menu lists", () => {
    const counts: NavBadgeCounts = { waiting: 3, olderWaiting: 2, inbox: 1 };
    const page = (badge?: "waiting" | "olderWaiting" | "inbox") => ({ menu: badge ? { badge } : undefined });
    expect(menuDotCount({ main: [page("waiting")], more: [page("inbox"), page("olderWaiting")] }, counts)).toBe(6);
    // "Older chats" switched off: its 2 are drawn nowhere, so they do not light the dot
    expect(menuDotCount({ main: [page("waiting")], more: [page("inbox")] }, counts)).toBe(4);
  });
});
