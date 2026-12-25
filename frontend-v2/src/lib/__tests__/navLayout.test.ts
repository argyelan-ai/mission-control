/**
 * lib/navLayout.ts — the main rows and the More page, derived from the
 * `nav.page` registry. The default must equal what the hand-written
 * functions it replaced produced (frozen copies below). Sabotage probes:
 * drop `alsoActiveFor` from Models (→ activeMainId table red), drop the
 * `landing` rule in `morePages` (→ More default red), drop the MAIN_MAX cut
 * (→ cap red), drop the `required` / `hideable` checks in `canPlace` (→ the
 * mutator rules red), make `activeMainId` take the first match instead of
 * the longest (→ longest-prefix red).
 */
import { describe, expect, it } from "vitest";
import { Server } from "lucide-react";
import { navPages, type NavPageEntry } from "@/extensionPoints/navPages";
import {
  activeMainId,
  DEFAULT_LAYOUT,
  MAIN_MAX,
  moreIsEmpty,
  morePages,
  moveInMain,
  reorderMain,
  resolveLayout,
  setPlacement,
} from "../navLayout";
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
  it("is Chat · Models · Knowledge in main, Benchmark off, the eleven others in More", () => {
    for (const stored of [undefined, null, DEFAULT_LAYOUT, { v: 2, main: ["files"] }, "junk"]) {
      const l = resolveLayout(stored);
      expect(ids(l.main)).toEqual(["chat", "models", "knowledge"]);
      expect(ids(l.more).sort()).toEqual(
        ["agents", "files", "home", "inbox", "insights", "memory", "older-chats", "repos", "schedule", "skills", "tasks"],
      );
      // In no menu by default (operator decision 25.12.2026); Cmd-K still finds it.
      expect(ids(l.off)).toEqual(["bench"]);
    }
  });
});

describe("resolveLayout — a stored layout is repaired, never trusted", () => {
  it("drops unknown ids and duplicates; missing pages take their default", () => {
    const l = resolveLayout({ v: 1, main: ["chat", "files", "ghost", "files"], more: ["models"], off: ["tasks"] });
    expect(ids(l.main)).toEqual(["chat", "files", "knowledge"]);
    expect(ids(l.more)).toContain("models");
    expect(ids(l.off)).toEqual(["tasks", "bench"]);
  });

  it("puts a required page back into main and an unhideable one into More", () => {
    const l = resolveLayout({ v: 1, main: ["models"], more: [], off: ["chat", "inbox"] });
    expect(ids(l.main)[0]).toBe("chat");
    expect(ids(l.more)).toContain("inbox");
    expect(ids(l.off)).not.toContain("inbox");
    expect(ids(l.off)).not.toContain("chat");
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

describe("activeMainId — the new chat view's page", () => {
  it("/chat lights Chat, like the sessions page", () => {
    const main = resolveLayout(undefined).main;
    expect(activeMainId("/chat", main)).toBe("chat");
    expect(activeMainId("/sessions", main)).toBe("chat");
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
    // + "older-chats": the one place for the chats before the chat core;
    // - "bench": in no menu by default since 25.12.2026.
    const oldOthers = ["home", "tasks", "inbox", "files", "repos", "schedule", "older-chats"]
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

describe("resolveLayout — more repairs", () => {
  it("a non-object or a wrong version is the default", () => {
    for (const stored of [42, [], { v: "1", main: ["files"] }, { v: 1, main: "files" }]) {
      expect(ids(resolveLayout(stored).main)).toEqual(["chat", "models", "knowledge"]);
    }
  });

  it("a stored order is kept as stored", () => {
    const l = resolveLayout({ v: 1, main: ["knowledge", "agents", "chat"], more: [], off: [] });
    expect(ids(l.main)).toEqual(["knowledge", "agents", "chat", "models"]);
  });

  it("a required page that is missing everywhere goes to the front of main", () => {
    const all = ids(navPages.all()).filter((id) => id !== "chat");
    const l = resolveLayout({ v: 1, main: ["models"], more: all.filter((id) => id !== "models"), off: [] });
    expect(ids(l.main)).toEqual(["chat", "models"]);
  });
});

describe("the mutators keep the rules", () => {
  const empty = DEFAULT_LAYOUT;

  it("setPlacement moves a page and returns a complete layout", () => {
    const next = setPlacement(empty, "agents", "main");
    expect(next.main).toEqual(["chat", "models", "knowledge", "agents"]);
    expect(next.more).not.toContain("agents");
    expect([...next.main, ...next.more, ...next.off].sort()).toEqual(ids(navPages.all()).sort());
  });

  it("setPlacement refuses More or off for Chat (required)", () => {
    expect(setPlacement(empty, "chat", "more").main).toContain("chat");
    expect(setPlacement(empty, "chat", "off").main).toContain("chat");
  });

  it("setPlacement refuses off for Inbox, but moves it to main and back", () => {
    expect(setPlacement(empty, "inbox", "off").off).not.toContain("inbox");
    const inMain = setPlacement(empty, "inbox", "main");
    expect(inMain.main).toContain("inbox");
    expect(setPlacement(inMain, "inbox", "more").more).toContain("inbox");
  });

  it(`setPlacement refuses a ${MAIN_MAX + 1}th main page`, () => {
    let l = setPlacement(empty, "agents", "main");
    l = setPlacement(l, "inbox", "main");
    l = setPlacement(l, "files", "main");
    expect(l.main).toHaveLength(MAIN_MAX);
    const refused = setPlacement(l, "tasks", "main");
    expect(refused.main).toHaveLength(MAIN_MAX);
    expect(refused.main).not.toContain("tasks");
  });

  it("moveInMain swaps neighbours and does nothing at either end", () => {
    expect(moveInMain(empty, "chat", 1).main).toEqual(["models", "chat", "knowledge"]);
    expect(moveInMain(empty, "chat", -1).main).toEqual(["chat", "models", "knowledge"]);
    expect(moveInMain(empty, "knowledge", 1).main).toEqual(["chat", "models", "knowledge"]);
    expect(moveInMain(empty, "files", 1).main).toEqual(["chat", "models", "knowledge"]);
  });

  it("reorderMain takes a reordering of the same rows, nothing else", () => {
    expect(reorderMain(empty, ["knowledge", "chat", "models"]).main).toEqual(["knowledge", "chat", "models"]);
    expect(reorderMain(empty, ["knowledge", "chat"]).main).toEqual(["chat", "models", "knowledge"]);
    expect(reorderMain(empty, ["knowledge", "chat", "files"]).main).toEqual(["chat", "models", "knowledge"]);
  });
});

describe("activeMainId — the longest own href wins", () => {
  const entry = (id: string, href: string, alsoActiveFor?: string[]): NavPageEntry => ({
    id,
    buildingBlock: "core",
    label: { key: `test.${id}`, fallback: id },
    icon: Server,
    href,
    defaultPlacement: "main",
    ...(alsoActiveFor ? { alsoActiveFor } : {}),
  });

  it("a nested route lights the nested row, whatever the row order", () => {
    const outer = entry("outer", "/lab");
    const inner = entry("inner", "/lab/deep");
    for (const main of [[outer, inner], [inner, outer]]) {
      expect(activeMainId("/lab/deep/x", main)).toBe("inner");
      expect(activeMainId("/lab/other", main)).toBe("outer");
    }
  });

  it("an own href beats another row's alsoActiveFor", () => {
    const parent = entry("parent", "/knowledge", ["/memory"]);
    const memory = entry("memory", "/memory");
    expect(activeMainId("/memory/n1", [parent, memory])).toBe("memory");
    expect(activeMainId("/memory/n1", [parent])).toBe("parent");
  });
});

describe("More can be empty", () => {
  it("not under the default", () => {
    expect(moreIsEmpty(resolveLayout(undefined))).toBe(false);
  });

  it("when every page outside main is off or sits on the Knowledge landing", () => {
    const main = ["chat", "models", "knowledge", "inbox"];
    const off = ids(navPages.all()).filter((id) => !main.includes(id) && id !== "memory" && id !== "skills");
    const l = resolveLayout({ v: 1, main, more: ["memory", "skills"], off });
    expect(moreIsEmpty(l)).toBe(true);
  });
});
