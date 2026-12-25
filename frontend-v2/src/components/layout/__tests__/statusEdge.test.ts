import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const src = join(__dirname, "../../..");
const css = readFileSync(join(src, "styles/globals.css"), "utf8");
const shell = readFileSync(join(src, "components/layout/AppShell.tsx"), "utf8");

/** The blur itself exists only on a real phone; this holds what WebKit asks
 *  for before it leaves it out (see the comment at .status-edge). */
describe("the strip under the status bar of the installed app (iOS 26+)", () => {
  const rule = /\n\.status-edge \{([^}]*)\}/.exec(css)?.[1] ?? "";

  it("is fixed, across the whole top, opaque and hit by the hit test", () => {
    expect(rule).toMatch(/position: fixed;/);
    expect(rule).toMatch(/top: 0;\s*left: 0;\s*right: 0;/);
    expect(rule).toMatch(/background-color: var\(--color-p2-bg\);/);
    expect(rule).toMatch(/height: max\(env\(safe-area-inset-top, 0px\), var\(--edge-min, 0px\)\);/);
    expect(rule).not.toMatch(/pointer-events|backdrop-filter|opacity/);
  });

  it("over the chat list and a chat it takes their near-black ground (template 24.12.2026), not the shell's grey", () => {
    expect(css).toMatch(/body:has\(\[data-conversation\]\) \.status-edge,\s*body:has\(\[data-chats-page\]\) \.status-edge \{ background-color: var\(--ui-background\); \}/);
  });

  it("is more than 10 px tall in the installed app, whose inset is 0", () => {
    expect(css).toMatch(/display-mode: standalone\) \{\s*:root \{ --edge-min: 12px; \}/);
  });

  it("the app is not installed as black-translucent: iOS then blurs whatever the page does", () => {
    expect(readFileSync(join(src, "app/layout.tsx"), "utf8")).toMatch(/statusBarStyle: "default"/);
  });

  it("stands in the shell of every page", () => {
    expect(shell).toContain("<StatusEdge />");
  });
});
