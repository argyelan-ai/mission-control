import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { HarnessIcon } from "../HarnessIcon";

function svgOf(harness: string, size = 12) {
  const { container } = render(<HarnessIcon harness={harness} size={size} />);
  const svg = container.querySelector("svg");
  if (!svg) throw new Error(`no svg rendered for ${harness}`);
  return svg;
}

describe("HarnessIcon", () => {
  it("renders the official Hermes Agent portrait for hermes, not a lucide fallback", () => {
    const { container } = render(<HarnessIcon harness="hermes" size={20} />);
    const img = container.querySelector("img");
    if (!img) throw new Error("no img rendered for hermes");
    expect(img.getAttribute("data-harness-mark")).toBe("hermes");
    expect(img.getAttribute("src")).toBe("/harness/hermes.png");
    expect(img.getAttribute("width")).toBe("20");
    expect(img.getAttribute("height")).toBe("20");
    expect(img.getAttribute("alt")).toBe("");
    expect(img.getAttribute("aria-hidden")).toBe("true");
    expect(container.querySelector("svg")).toBeNull();
  });

  it("renders the official Kimi Code mark for kimi", () => {
    const svg = svgOf("kimi", 16);
    expect(svg.getAttribute("data-harness-mark")).toBe("kimi");
    expect(svg.getAttribute("fill")).toBe("currentColor");
    expect(svg.getAttribute("width")).toBe("16");
  });

  it("renders the official omp mark for omp", () => {
    const svg = svgOf("omp", 24);
    expect(svg.getAttribute("data-harness-mark")).toBe("omp");
    expect(svg.getAttribute("fill")).toBe("currentColor");
    expect(svg.getAttribute("height")).toBe("24");
  });

  it("renders the official Claude mark (one filled path, no hand-drawn rays) for claude", () => {
    const svg = svgOf("claude", 18);
    expect(svg.getAttribute("data-harness-mark")).toBe("claude");
    expect(svg.getAttribute("fill")).toBe("currentColor");
    expect(svg.querySelectorAll("line").length).toBe(0);
    expect(svg.querySelectorAll("path").length).toBe(1);
    expect(svg.querySelector("path")?.getAttribute("d")).toMatch(/^M4\.709 15\.955/);
  });

  it("keeps the hand-drawn mark for grok", () => {
    expect(svgOf("grok").getAttribute("data-harness-mark")).toBe("grok");
  });

  it("uses lucide fallbacks where no reusable official icon exists", () => {
    expect(svgOf("openclaude").getAttribute("class")).toMatch(/lucide-boxes/);
    expect(svgOf("jarvis").getAttribute("class")).toMatch(/lucide-audio-waveform/);
    expect(svgOf("something-new").getAttribute("class")).toMatch(/lucide-terminal/);
  });

  it("keeps custom marks from shrinking in flex rows, like the lucide branch", () => {
    for (const h of ["hermes", "kimi", "omp", "claude", "grok"]) {
      const { container } = render(<HarnessIcon harness={h} style={{ color: "red" }} />);
      const svg = container.querySelector("[data-harness-mark]") as HTMLElement;
      expect(svg.style.flexShrink, h).toBe("0");
      expect(svg.style.color, h).toBe("red");
    }
  });

  it("treats prototype keys as unknown harnesses (terminal fallback, no crash)", () => {
    for (const h of ["constructor", "toString", "__proto__", "hasOwnProperty", "valueOf"]) {
      expect(svgOf(h).getAttribute("class"), h).toMatch(/lucide-terminal/);
    }
  });

  it("draws no invisible geometry in the omp mark", () => {
    // currentColor dots on a currentColor bar can never be seen
    expect(svgOf("omp").querySelectorAll("circle").length).toBe(0);
  });
});
