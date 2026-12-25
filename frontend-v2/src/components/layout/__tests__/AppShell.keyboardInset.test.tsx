/**
 * AppShell height vs. on-screen keyboard (defect 2, operator finding 15.09.2026).
 *
 * `useKeyboardInset` (MOBILE-SPEC M9) has always provided `--keyboard-inset`
 * — nobody read it. The shell stayed on `100dvh` and
 * stayed at full window height while the visual viewport shrank by the
 * keyboard: the thread's input row disappeared below it.
 * Measured in Chromium 390x844 with a 300px keyboard: 284px below the
 * visible edge, at 430x932 it was 268px.
 *
 * jsdom does no layout. This test therefore checks the contract in
 * globals.css — the same approach as `ChatView.test.tsx` for `.pt-safe-top`.
 * The proof on the live object is provided separately by the browser measurement.
 */
import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// Strip comments: the rationale names `--keyboard-inset` itself, and a
// test that trips on comment text checks the docs instead of the rule.
const GLOBALS_CSS = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "../../../styles/globals.css"),
  "utf-8",
).replace(/\/\*[\s\S]*?\*\//g, "");

/** Rule body of the `.app-shell-height` declaration below an at-rule. */
function shellHeightUnder(atRule: string): string | undefined {
  let from = 0;
  for (;;) {
    const start = GLOBALS_CSS.indexOf(atRule, from);
    if (start === -1) return undefined;
    const open = GLOBALS_CSS.indexOf("{", start);
    const close = GLOBALS_CSS.indexOf("\n}", open);
    // `@media (max-width: 767px)` exists several times (among others the
    // iOS zoom lock); what is looked for is the block that really sets the shell.
    const body = GLOBALS_CSS.slice(open, close);
    if (body.includes(".app-shell-height")) return body;
    from = start + atRule.length;
  }
}

describe("AppShell height subtracts the keyboard", () => {
  it("factors --keyboard-inset into the shell height", () => {
    // Without the fallback value the height would be invalid if the variable is missing
    // and the shell would collapse — `0px` keeps the normal state stable.
    expect(shellHeightUnder("@media (max-width: 767px) {")).toMatch(
      /\.app-shell-height\s*\{[^}]*height:\s*calc\(100dvh\s*-\s*var\(--keyboard-inset,\s*0px\)\)/,
    );
  });

  it("does the same for the installed PWA, whose shell hangs on 100lvh", () => {
    const block = shellHeightUnder(
      "@media (max-width: 767px) and (display-mode: standalone)",
    );
    expect(block).toBeDefined();
    expect(block).toMatch(/height:\s*calc\(min\(100lvh, 100dvh \+ env\(safe-area-inset-top, 0px\)\)\s*-\s*var\(--keyboard-inset,\s*0px\)\)/);
  });

  it("keeps desktop out: no inset rule outside a max-width-767px query", () => {
    const hits = [...GLOBALS_CSS.matchAll(/--keyboard-inset/g)];
    expect(hits.length).toBeGreaterThan(0);
    for (const hit of hits) {
      // Next opening at-rule above the find. If a `}` sits between
      // it and the find, the rule no longer belongs to any media block
      // — then it applies globally, also on the desktop.
      const before = GLOBALS_CSS.slice(0, hit.index);
      const at = before.lastIndexOf("@media");
      expect(at).toBeGreaterThanOrEqual(0);
      const scope = before.slice(at, before.indexOf("\n", at));
      expect(scope).toMatch(/\(max-width:\s*767px\)/);
      expect(before.slice(before.indexOf("{", at)).includes("}")).toBe(false);
    }
  });
});
