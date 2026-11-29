/**
 * Classic vs. overlay scrollbars, decided before the first paint. Styling
 * `::-webkit-scrollbar` turns macOS overlay bars (0 px, auto-hiding) into
 * classic bars that take room — so the thin quiet bars only apply where the
 * system already shows space-taking bars (`data-scrollbars="classic"`).
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { SCROLLBAR_INIT_SCRIPT } from "@/lib/scrollbarScript";

const run = () => new Function(SCROLLBAR_INIT_SCRIPT)();

function fakeBar(width: number) {
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(100);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(100 - width);
}

afterEach(() => {
  vi.restoreAllMocks();
  document.documentElement.removeAttribute("data-scrollbars");
});

describe("scrollbar init script", () => {
  it("marks classic (space-taking) scrollbars", () => {
    fakeBar(15);
    run();
    expect(document.documentElement.getAttribute("data-scrollbars")).toBe("classic");
  });

  it("leaves overlay scrollbars (0 px) alone", () => {
    fakeBar(0);
    run();
    expect(document.documentElement.hasAttribute("data-scrollbars")).toBe(false);
  });

  it("removes its probe again", () => {
    fakeBar(15);
    const before = document.documentElement.childElementCount;
    run();
    expect(document.documentElement.childElementCount).toBe(before);
  });

  it("never throws (old engines, odd documents)", () => {
    vi.spyOn(document, "createElement").mockImplementation(() => {
      throw new Error("nope");
    });
    expect(run).not.toThrow();
  });
});
