/**
 * The phone's overview (`/chats`, operator picture 25.12.2026
 * `navigation/eine-uebersicht/2.png`): what its More unfolds in place, from
 * the one `nav.page` register through the user's layout.
 */
import { describe, expect, it } from "vitest";
import { Bot } from "lucide-react";
import type { NavPageEntry } from "@/extensionPoints/navPages";
import { resolveLayout } from "@/lib/navLayout";
import { CHATS_HREF, moreFold } from "@/lib/navSheet";

const p = (id: string, extra: Partial<NavPageEntry> = {}): NavPageEntry => ({
  id,
  href: `/${id}`,
  label: { key: `nav.${id}`, fallback: id },
  icon: Bot,
  order: 0,
  defaultPlacement: "more",
  buildingBlock: "core",
  ...extra,
});

const pages = [
  p("chat", { href: "/sessions", defaultPlacement: "main", required: true, order: 1, menu: { hrefFrom: "lastChat", badge: "waiting" } }),
  p("models", { defaultPlacement: "main", order: 2 }),
  p("knowledge", { defaultPlacement: "main", order: 3 }),
  p("agents", { phoneRank: 2, sheetRank: 1, order: 4 }),
  p("insights", { phoneRank: 1, sheetRank: 2, order: 5 }),
  p("memory", { landing: "knowledge", order: 6 }),
  p("skills", { landing: "knowledge", sheetRank: 3, order: 7 }),
  p("files", { order: 8 }),
  p("inbox", { order: 9, hideable: false, menu: { badge: "inbox" } }),
];

const ids = (list: readonly NavPageEntry[]) => list.map((e) => e.id);
const byId = (e: NavPageEntry) => e.id;

describe("moreFold", () => {
  it("unfolds the ranked pages of More first, then every other page of the More page; nothing twice, no main page", () => {
    const fold = moreFold(resolveLayout(null, pages), byId);
    // Ranked: agents 1, insights 2, skills 3 (linked on Knowledge, still listed);
    // then the More page's own: used most, then by name. Memory sits on Knowledge.
    expect(ids(fold)).toEqual(["agents", "insights", "skills", "files", "inbox"]);
    expect(new Set(ids(fold)).size).toBe(fold.length);
    for (const main of ["chat", "models", "knowledge"]) expect(ids(fold)).not.toContain(main);
  });

  it("follows the user's layout: a page moved to main leaves the fold, a page switched off is nowhere", () => {
    const layout = resolveLayout(
      { v: 1, main: ["chat", "inbox", "agents", "models", "knowledge"], more: ["files", "insights", "memory", "skills"], off: [] },
      pages,
    );
    expect(ids(moreFold(layout, byId))).toEqual(["insights", "skills", "files"]);
    const off = moreFold(resolveLayout({ v: 1, main: ["chat", "models"], more: [], off: ["insights", "files"] }, pages), byId);
    expect(ids(off)).not.toContain("insights");
    expect(ids(off)).not.toContain("files");
  });

  it("with Knowledge out of main, Memory is unfolded too (its landing is gone)", () => {
    const layout = resolveLayout({ v: 1, main: ["chat", "models"], more: ["knowledge", "memory"], off: [] }, pages);
    expect(ids(moreFold(layout, byId))).toContain("memory");
  });

  it("the overview is the new chats list", () => {
    expect(CHATS_HREF).toBe("/chats");
  });
});
