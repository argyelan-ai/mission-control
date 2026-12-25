/**
 * The phone menu sheet (operator template 24.12.2026, `neu-handy-menu`):
 * the rarer pages on top, the main pages at the thumb below, all from the
 * one `nav.page` register through the user's layout. Chat leads to the new
 * chats list, never to the old sessions page.
 */
import { describe, expect, it } from "vitest";
import { Bot } from "lucide-react";
import type { NavPageEntry } from "@/extensionPoints/navPages";
import { resolveLayout } from "@/lib/navLayout";
import { CHATS_HREF, sheetHref, sheetPages } from "@/lib/navSheet";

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
  p("chat", { href: "/sessions", defaultPlacement: "main", required: true, order: 1, menu: { hrefFrom: "lastChat" } }),
  p("models", { defaultPlacement: "main", order: 2 }),
  p("knowledge", { defaultPlacement: "main", order: 3 }),
  p("agents", { phoneRank: 2, order: 4 }),
  p("insights", { phoneRank: 1, order: 5 }),
  p("memory", { landing: "knowledge", order: 6 }),
  p("files", { order: 7 }),
  p("bench", { order: 8 }),
];

describe("sheetPages", () => {
  it("puts the main pages at the thumb and every other page above them, nothing twice", () => {
    const { rare, main } = sheetPages(resolveLayout(null, pages), (e) => e.id);
    expect(main.map((e) => e.id)).toEqual(["chat", "models", "knowledge"]);
    // Used most first (phone rank), then the rest by name; Memory sits on the Knowledge landing.
    expect(rare.map((e) => e.id)).toEqual(["insights", "agents", "bench", "files"]);
    const all = [...rare, ...main].map((e) => e.id);
    expect(new Set(all).size).toBe(all.length);
  });

  it("follows the user's layout: a page moved to main leaves the top, a page switched off is not offered", () => {
    const layout = resolveLayout({ v: 1, main: ["chat", "agents", "models"], more: ["files", "knowledge"], off: ["bench"] }, pages);
    const { rare, main } = sheetPages(layout, (e) => e.id);
    expect(main.map((e) => e.id)).toEqual(["chat", "agents", "models"]);
    expect(rare.map((e) => e.id)).not.toContain("agents");
    expect(rare.map((e) => e.id)).not.toContain("bench");
    expect(rare.map((e) => e.id)).toContain("files");
  });
});

describe("sheetHref", () => {
  it("Chat opens the new chats list, never the old sessions page", () => {
    expect(sheetHref(pages[0])).toBe(CHATS_HREF);
    expect(CHATS_HREF).toBe("/chats");
  });
  it("every other page opens its own route", () => {
    expect(sheetHref(pages[1])).toBe("/models");
  });
});
