/**
 * lib/navLayout.ts — the main rows and the More page, derived from the
 * `nav.page` registry. The default must equal what the hand-written
 * functions it replaced produced (frozen copies below). Sabotage probes:
 * drop `alsoActiveFor` from Models (→ activeMainId table red), drop the
 * `landing` rule in `morePages` (→ More default red), drop the MAIN_MAX cut
 * (→ cap red).
 */
import { describe, expect, it } from "vitest";
import { Server } from "lucide-react";
import { navPages, type NavPageEntry } from "@/extensionPoints/navPages";
import { activeMainId, DEFAULT_LAYOUT, MAIN_MAX, morePages, resolveLayout } from "../navLayout";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";

/** Frozen copy of lib/mobileNav.ts `activeTabFor` before the registry (PR C1). */
function oldActiveTabFor(pathname: string): string | null {
  if (pathname === "/" || pathname.startsWith("/sessions")) return "chat";
  if (pathname.startsWith("/runtimes") || pathname.startsWith("/bench")) return "models";
  if (pathname.startsWith("/knowledge") || pathname.startsWith("/memory") || pathname.startsWith("/skills")) {
    return "knowledge";
  }
  return null;
}

/** Every app route plus sub-routes and near misses. */
const ROUTES = [
  "/", "/sessions", "/sessions?agent=a1", "/runtimes", "/runtimes/x", "/bench", "/bench/run/1",
  "/knowledge", "/memory", "/memory/n1", "/skills", "/skills/s", "/home", "/tasks", "/agents",
  "/agents/a1", "/inbox", "/insights", "/files", "/repos", "/schedule", "/settings", "/more",
  "/office", "/loops", "/login", "/nope",
];

const ids = (list: readonly NavPageEntry[]) => list.map((p) => p.id);
const nav = (catalog: unknown) => (catalog as { nav: Record<string, string> }).nav;
const labelIn = (catalog: unknown) => (p: NavPageEntry) => nav(catalog)[p.label.key.replace(/^nav\./, "")] ?? p.label.fallback;

describe("resolveLayout — the default", () => {
  it("is Chat · Models · Knowledge in main, the eleven others in More, nothing off", () => {
    for (const stored of [undefined, null, DEFAULT_LAYOUT, { v: 2, main: ["files"] }, "junk"]) {
      const l = resolveLayout(stored);
      expect(ids(l.main)).toEqual(["chat", "models", "knowledge"]);
      expect(ids(l.more).sort()).toEqual(
        ["agents", "bench", "files", "home", "inbox", "insights", "memory", "repos", "schedule", "skills", "tasks"],
      );
      expect(l.off).toEqual([]);
    }
  });
});

describe("resolveLayout — a stored layout is repaired, never trusted", () => {
  it("drops unknown ids and duplicates; missing pages take their default", () => {
    const l = resolveLayout({ v: 1, main: ["chat", "files", "ghost", "files"], more: ["models"], off: ["tasks"] });
    expect(ids(l.main)).toEqual(["chat", "files", "knowledge"]);
    expect(ids(l.more)).toContain("models");
    expect(ids(l.off)).toEqual(["tasks"]);
  });

  it("puts a required page back into main and an unhideable one into More", () => {
    const l = resolveLayout({ v: 1, main: ["models"], more: [], off: ["chat", "inbox"] });
    expect(ids(l.main)[0]).toBe("chat");
    expect(ids(l.more)).toContain("inbox");
    expect(ids(l.off)).toEqual([]);
  });

  it(`caps main at ${MAIN_MAX}; the surplus goes to More`, () => {
    const all = ids(navPages.all());
    const l = resolveLayout({ v: 1, main: all, more: [], off: [] });
    expect(l.main.length).toBe(MAIN_MAX);
    expect(l.main.length + l.more.length).toBe(all.length);
  });
});

describe("activeMainId under the default equals the old activeTabFor", () => {
  const main = resolveLayout(undefined).main;
  it.each(ROUTES)("%s", (route) => {
    expect(activeMainId(route.split("?")[0], main)).toBe(oldActiveTabFor(route.split("?")[0]));
  });
});

describe("morePages under the default equals the old sheetPages", () => {
  it.each([
    ["en", en],
    ["de", de],
  ])("%s: same groups, same order", (_lang, catalog) => {
    const labelOf = labelIn(catalog);
    const { usedMost, others } = morePages(resolveLayout(undefined), labelOf);
    // Frozen output of the old sheetPages: ranked pages, then the rest alphabetical.
    expect(ids(usedMost)).toEqual(["agents", "insights"]);
    const oldOthers = ["home", "tasks", "inbox", "files", "bench", "repos", "schedule"]
      .map((id) => navPages.get(id)!)
      .sort((a, b) => labelOf(a).localeCompare(labelOf(b)));
    expect(ids(others)).toEqual(ids(oldOthers));
  });

  it("does not repeat a page whose landing parent is in main (Memory, Skills under Knowledge)", () => {
    const { usedMost, others } = morePages(resolveLayout(undefined), (p) => p.label.fallback);
    expect([...ids(usedMost), ...ids(others)]).not.toContain("memory");
    expect([...ids(usedMost), ...ids(others)]).not.toContain("skills");
  });

  it("a new page registered for More shows up there without touching the More page", () => {
    const off = navPages.register({
      id: "test-aardvark",
      buildingBlock: "core",
      label: { key: "test.aardvark", fallback: "Aardvark" },
      icon: Server,
      href: "/aardvark",
      defaultPlacement: "more",
    });
    try {
      const { others } = morePages(resolveLayout(undefined), (p) => p.label.fallback);
      expect(ids(others)[0]).toBe("test-aardvark");
    } finally {
      off();
    }
    expect(navPages.has("test-aardvark")).toBe(false);
  });
});
