/**
 * sheetPages — the More page's pages as NavItems for the legacy QuickSheet,
 * a thin wrapper over lib/navLayout.ts `morePages` (the `nav.page` registry,
 * ADR-107). The rules themselves are tested in navLayout.test.ts.
 */
import { describe, expect, it } from "vitest";
import { FROZEN_ITEMS, type NavItem } from "../nav";
import { sheetPages } from "../mobileNav";

const hrefs = (items: NavItem[]) => items.map((i) => i.href);

describe("sheetPages", () => {
  it("offers today's More pages: Used most by rank, Others alphabetical", () => {
    const { usedMost, others } = sheetPages();
    expect(hrefs(usedMost)).toEqual(["/agents", "/insights"]);
    expect(hrefs(others)).toEqual(["/bench", "/files", "/home", "/inbox", "/repos", "/schedule", "/tasks"]);
  });

  it("sorts Others by the caller's label (German sorts differently)", () => {
    const de: Record<string, string> = { "/schedule": "Zeitplan", "/files": "Dateien", "/tasks": "Aufgaben", "/inbox": "Eingang" };
    const deOrder = hrefs(sheetPages((i) => de[i.href] ?? i.label).others);
    expect(deOrder[0]).toBe("/tasks");
    expect(deOrder.indexOf("/schedule")).toBe(deOrder.length - 1);
  });

  it("never offers a main row, Settings, Memory, Skills or a frozen page", () => {
    const { usedMost, others } = sheetPages();
    const offered = [...hrefs(usedMost), ...hrefs(others)];
    for (const h of ["/sessions", "/runtimes", "/knowledge", "/settings", "/memory", "/skills", ...FROZEN_ITEMS.map((i) => i.href)]) {
      expect(offered).not.toContain(h);
    }
  });
});
