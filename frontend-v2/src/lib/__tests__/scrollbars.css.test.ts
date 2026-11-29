/**
 * Thin, quiet scrollbars app-wide (globals.css). jsdom cannot paint a
 * scrollbar, so this pins the rules themselves: mouse/trackpad only, a
 * transparent thumb until hover/keyboard focus, 6 px rounded thumb in a
 * colour token, no track — and no `scrollbar-color` where it would switch
 * Chrome's `::-webkit-scrollbar` styling off.
 */
import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

const css = readFileSync(resolve(__dirname, "../../styles/globals.css"), "utf8");

/** The body of the first block that starts with `head` (balanced braces). */
function block(src: string, head: string): string {
  const at = src.indexOf(head);
  if (at < 0) return "";
  const open = src.indexOf("{", at);
  let depth = 0;
  for (let i = open; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}" && --depth === 0) return src.slice(open + 1, i);
  }
  return "";
}

const fine = block(css, "@media (hover: hover) and (pointer: fine) {\n  [data-scrollbars=\"classic\"]");
const firefox = block(fine, "@supports not selector(::-webkit-scrollbar)");
const rule = (src: string, selector: string) => block(src, selector).trim();

describe("app-wide scrollbars", () => {
  it("live in a mouse/trackpad-only block — touch keeps its native bars", () => {
    expect(fine).not.toBe("");
  });

  it("WebKit/Blink: 10 px bar with a 2 px transparent border = 6 px rounded thumb, no track", () => {
    expect(rule(fine, "[data-scrollbars=\"classic\"]::-webkit-scrollbar,")).toMatch(/width:\s*10px;\s*height:\s*10px;\s*background:\s*transparent/);
    expect(rule(fine, "[data-scrollbars=\"classic\"]::-webkit-scrollbar-track,")).toMatch(/background:\s*transparent/);
    const thumb = rule(fine, "[data-scrollbars=\"classic\"]::-webkit-scrollbar-thumb,");
    expect(thumb).toMatch(/background-color:\s*transparent/);
    expect(thumb).toMatch(/border:\s*2px solid transparent/);
    expect(thumb).toMatch(/border-radius:\s*var\(--radius-full\)/);
    expect(thumb).toMatch(/background-clip:\s*content-box/);
  });

  it("WebKit/Blink: the thumb shows while scrolling (attribute), never via :hover/:focus of the scroller", () => {
    expect(fine).toMatch(/\[data-scrollbars="classic"\]\[data-scrolling\]::-webkit-scrollbar-thumb,\s*\[data-scrollbars="classic"\] \[data-scrolling\]::-webkit-scrollbar-thumb\s*\{\s*background-color:\s*var\(--color-border-strong\)/);
    expect(fine).toMatch(/\[data-scrollbars="classic"\] ::-webkit-scrollbar-thumb:hover,\s*\[data-scrollbars="classic"\] ::-webkit-scrollbar-thumb:active\s*\{\s*background-color:\s*var\(--color-text-dim\)/);
    // Chromium leaves the thumb stale on a hover/focus change of the scroller.
    const webkit = fine.replace(firefox, "");
    expect(webkit).not.toMatch(/:(?:hover|focus-visible|focus-within|has\([^)]*\))::-webkit-scrollbar-thumb/);
  });

  it("Firefox: thin + transparent at rest, token on hover — at zero specificity", () => {
    expect(firefox).toMatch(/:where\(\*\)\s*\{\s*scrollbar-width:\s*thin;\s*scrollbar-color:\s*transparent transparent/);
    expect(firefox).toMatch(/:where\(\*:hover, \*:focus-visible, \*:has\(:focus-visible\)\)\s*\{\s*scrollbar-color:\s*var\(--color-border-strong\) transparent/);
  });

  // macOS overlay bars (0 px) must stay native: every WebKit rule sits under
  // the classic gate that lib/scrollbarScript.ts sets before the first paint.
  it("styles WebKit bars only on classic-scrollbar systems (overlay bars stay native)", () => {
    const outsideFirefox = fine.replace(firefox, "").replace(/\/\*[\s\S]*?\*\//g, "");
    const selectors = outsideFirefox.split("}").map((r) => r.split("{")[0]).filter((sel) => sel.includes("::-webkit-scrollbar") && !sel.trim().startsWith("@supports"));
    expect(selectors.length).toBeGreaterThan(0);
    for (const group of selectors) {
      for (const sel of group.split(",")) expect(sel.trim()).toMatch(/^\[data-scrollbars="classic"\]/);
    }
  });

  it("no literal colours in the scrollbar rules (design ratchet: tokens only)", () => {
    expect(fine).not.toMatch(/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/);
  });

  it("no scrollbar-color outside the Firefox branch — it would switch Chrome's ::-webkit-scrollbar styling off", () => {
    const outside = css.replace(firefox, "");
    expect(outside).not.toMatch(/scrollbar-color\s*:/);
  });
});
