import { describe, it, expect } from "vitest";
import { existsSync } from "node:fs";
import path from "node:path";
import { CHROME_ITEMS, FROZEN_ITEMS, isFrozenRoute } from "../nav";
import { navPages } from "@/extensionPoints/navPages";

describe("chrome items", () => {
  it("Settings is chrome, never a nav.page entry (nobody can hide the page that undoes a layout)", () => {
    expect(CHROME_ITEMS).toEqual(["/settings"]);
    for (const href of CHROME_ITEMS) {
      expect(navPages.all().some((p) => p.href === href)).toBe(false);
    }
  });
});

// Etappe 2 "clean up" (ADR-102 §3): pages with 0 views in 14 days left every
// menu. Nothing is deleted — the route stays, the page is read-only.
describe("frozen pages", () => {
  const frozen = ["/office", "/loops"];

  it("lists Office and Loops as frozen", () => {
    expect(FROZEN_ITEMS.map((i) => i.href).sort()).toEqual([...frozen].sort());
  });

  it("are no nav.page entry, so no menu offers them (main rows, More, Cmd-K, Settings › Navigation)", () => {
    const pages = navPages.all().map((p) => p.href);
    for (const h of frozen) expect(pages, `${h} is a nav.page entry`).not.toContain(h);
  });

  it("keeps their pages, so the URL still opens them", () => {
    const appDir = path.resolve(__dirname, "../../app");
    for (const item of FROZEN_ITEMS) {
      expect(existsSync(path.join(appDir, item.href, "page.tsx")), `${item.href} has no page`).toBe(true);
    }
  });

  it("answers isFrozenRoute for the route and its sub-routes only", () => {
    expect(isFrozenRoute("/loops")).toBe(true);
    expect(isFrozenRoute("/office")).toBe(true);
    expect(isFrozenRoute("/sessions")).toBe(false);
    expect(isFrozenRoute("/loopsy")).toBe(false);
  });
});
