/**
 * The safe-area contract of the phone (iPhone 15 and up, installed app with
 * a translucent status bar): the page lies under the status bar and the
 * island, so everything that sticks to an edge takes the inset from the one
 * place in globals.css. jsdom does no layout, so this reads the sources; the
 * pictures with real insets come from `scripts/chat-dev` (see the PR).
 */
import { describe, expect, it } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "../../..");
const read = (rel: string) => readFileSync(join(SRC, rel), "utf-8");
const CSS = read("styles/globals.css");

/** A full-height layer on a screen edge, found by its classes. */
const LAYER = /\bfixed\b[^"`']*\b(inset-0|top-0|inset-y-0)\b|\b(inset-0|top-0|inset-y-0)\b[^"`']*\bfixed\b/;
/** What lets a layer off: it keeps clear of the top inset itself, or it is a
 *  backdrop (edge to edge on purpose), or it grows from the bottom edge and its
 *  height is capped by `--sheet-top-gap`. */
const KEEPS_CLEAR = /pt-safe|pt-island|p-edge|h-inset-top|safe-area-inset-top|scrim|items-end/;

const files = (dir: string): string[] =>
  readdirSync(join(SRC, dir), { withFileTypes: true }).flatMap((e) => {
    const rel = `${dir}/${e.name}`;
    if (e.isDirectory()) return e.name === "__tests__" ? [] : files(rel);
    return /\.tsx$/.test(e.name) && !/\.test\./.test(e.name) ? [rel] : [];
  });

describe("safe-area contract", () => {
  it("has one helper per job, all reading env() with a 0 fallback", () => {
    expect(CSS).toMatch(/\.h-inset-top\s*\{\s*height:\s*max\(env\(safe-area-inset-top,\s*0px\),\s*var\(--edge-min,\s*0px\)\)/);
    expect(CSS).toMatch(/--sheet-top-gap:\s*calc\(env\(safe-area-inset-top,\s*0px\)\s*\+\s*0\.5rem\)/);
    const edge = CSS.slice(CSS.indexOf("\n.p-edge {"), CSS.indexOf("\n:root {\n  --sheet-top-gap"));
    for (const side of ["top", "right", "bottom", "left"]) expect(edge).toContain(`env(safe-area-inset-${side}, 0px)`);
  });

  it("puts the chat header below the status bar and the island", () => {
    const view = read("components/conversation/ConversationView.tsx");
    const spacer = view.indexOf('className="h-inset-top ');
    expect(spacer).toBeGreaterThan(-1);
    expect(spacer).toBeLessThan(view.indexOf("<header"));
  });

  it("gives the phone header the measures of the Claude app, and keeps the desktop one", () => {
    const view = read("components/conversation/ConversationView.tsx");
    const header = view.match(/<header className="([^"]*)"/)![1];
    expect(header).toMatch(/(^| )h-11( |$)/); // a row of 44
    expect(header).toMatch(/(^| )px-4( |$)/); // 16 at the sides
    expect(header).toMatch(/(^| )gap-3( |$)/); // 12 between circle and title
    expect(header).not.toMatch(/(^| )hairline-b( |$)/); // no line under it on the phone
    expect(header).toContain("md:hairline-b md:h-12".split(" ")[0]); // the desktop line stays
    expect(header).toContain("md:h-12");
    expect(view).toMatch(/size-11 rounded-full hairline md:hidden/); // the back circle, 44
  });

  it("gives the app shell the side insets of a landscape phone", () => {
    expect(read("components/layout/AppShell.tsx")).toMatch(/className="[^"]*\bapp-shell-height\b[^"]*\bpx-safe\b/);
  });

  it("keeps toasts clear of the home bar and the landscape side", () => {
    expect(read("components/shared/ToastRenderer.tsx")).toContain("toast-corner");
    expect(CSS).toMatch(/\.toast-corner\s*\{[^}]*bottom:[^;]*env\(safe-area-inset-bottom[^}]*right:[^;]*env\(safe-area-inset-right/);
  });

  it("keeps sheets and dialogs off the island", () => {
    const overlay = read("components/foundation/Overlay.tsx");
    expect(overlay).toContain("max(52px,var(--sheet-top-gap))");
    expect(overlay).toContain("p-edge");
    expect(read("components/shared/SlideOverPanel.tsx")).toContain("var(--sheet-top-gap)");
  });

  it("finds every full-height layer of the chat that ignores the top inset", () => {
    const bad: string[] = [];
    for (const f of [...files("components/conversation"), ...files("components/foundation"), "app/chat/page.tsx"]) {
      for (const m of read(f).matchAll(/"([^"\n]*)"|`([^`\n]*)`/g)) {
        const cls = m[1] ?? m[2];
        if (LAYER.test(cls) && !KEEPS_CLEAR.test(cls)) bad.push(`${f}: ${cls}`);
      }
    }
    expect(bad).toEqual([]);
  });

  it("would find a new layer without the inset (the scan itself)", () => {
    expect(LAYER.test("ui-scope fixed inset-0 z-200 flex flex-col bg-ui-background")).toBe(true);
    expect(KEEPS_CLEAR.test("ui-scope fixed inset-0 z-200 flex flex-col bg-ui-background")).toBe(false);
    expect(KEEPS_CLEAR.test("fixed inset-0 flex flex-col pt-safe")).toBe(true);
  });
});
