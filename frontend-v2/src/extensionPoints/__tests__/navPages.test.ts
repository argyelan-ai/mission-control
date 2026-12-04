/**
 * Extension point `nav.page` (ADR-107): every page with a menu entry is one
 * registry entry. Sabotage probes: drop the `bench-studio` building block from
 * the bench entry (→ "a switched-off vertical" red), import `@/lib/nav` in
 * navPages.ts (→ "imports" red), remove a page's `app/**​/page.tsx` (→ "route" red).
 */
import { describe, it, expect, vi } from "vitest";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { navPages } from "../navPages";

const APP = join(__dirname, "..", "..", "app");

describe("nav.page built-ins", () => {
  it("the default main rows are Chat · Models · Knowledge, in that order", () => {
    expect(navPages.all().filter((p) => p.defaultPlacement === "main").map((p) => p.id)).toEqual([
      "chat",
      "models",
      "knowledge",
    ]);
  });

  it("every page's route exists in the app", () => {
    for (const p of navPages.all()) {
      expect(existsSync(join(APP, p.href.slice(1), "page.tsx")), `${p.href} has no page.tsx`).toBe(true);
    }
  });

  it("Chat is required and Inbox cannot be switched off", () => {
    expect(navPages.get("chat")?.required).toBe(true);
    expect(navPages.get("inbox")?.hideable).toBe(false);
  });

  it("navPages.ts imports nothing from components or lib/nav (no import cycle)", () => {
    const src = readFileSync(join(__dirname, "..", "navPages.ts"), "utf8");
    expect(src).not.toMatch(/["']@\/components\//);
    expect(src).not.toMatch(/["'](@\/lib\/nav|\.\.\/lib\/nav)["']/);
  });
});

describe("nav.page with the bench vertical switched off", () => {
  it("registers no bench entry", async () => {
    vi.resetModules();
    vi.doMock("@/lib/verticals", () => ({ VERTICALS: { benchStudio: false } }));
    const { navPages: stripped } = await import("../navPages");
    expect(stripped.has("bench")).toBe(false);
    expect(stripped.all().some((p) => p.href === "/bench")).toBe(false);
    vi.doUnmock("@/lib/verticals");
    vi.resetModules();
  });
});
