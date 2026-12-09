import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MarkdownContent } from "./MarkdownContent";

/**
 * Operator finding 2026-09-01: "tables are not rendered correctly" and
 * "please distinguish headings by colour as in Claude Code".
 *
 * Tables are GitHub Markdown (GFM) — without the plugin react-markdown
 * outputs the pipe lines as running text. That is exactly what happened here.
 */
describe("MarkdownContent", () => {
  it("renders a markdown table as a table", () => {
    const md = [
      "| Modell | Tempo |",
      "| --- | --- |",
      "| GLM | 36 t/s |",
    ].join("\n");

    const { container } = render(<MarkdownContent content={md} />);

    expect(container.querySelector("table")).not.toBeNull();
    expect(container.querySelectorAll("th")).toHaveLength(2);
    expect(container.querySelectorAll("td")).toHaveLength(2);
    expect(screen.getByText("36 t/s")).toBeTruthy();
  });

  it("renders strikethrough text and task lists (GFM)", () => {
    const { container } = render(
      <MarkdownContent content={"~~weg~~\n\n- [x] erledigt\n- [ ] offen"} />,
    );
    expect(container.querySelector("del")).not.toBeNull();
    expect(container.querySelectorAll('input[type="checkbox"]').length).toBe(2);
  });

  it("faerbt Ueberschriften-Ebenen unterschiedlich", () => {
    const { container } = render(
      <MarkdownContent content={"# Eins\n\n## Zwei\n\n### Drei"} />,
    );
    const colors = ["h1", "h2", "h3"].map(
      (t) => (container.querySelector(t) as HTMLElement).style.color,
    );
    expect(new Set(colors).size).toBe(3);
    expect(colors.every((c) => c.length > 0)).toBe(true);
  });

  // Operator finding 2026-09-19 (iPhone, after #634): a fenced block WITHOUT a
  // language tag used to run into the inline branch — no scroller of its own, and
  // `white-space: pre` in the <pre> prevents any wrapping, even for lines
  // with only spaces. The <pre> became 194px wider than the transcript and
  // pushed the whole chat sideways (playwright/chat-transcript-width.mjs
  // measures the layout; this test pins the contract on the component).
  it("gives fenced blocks without a language tag their own scroller on the pre", () => {
    const { container } = render(
      <MarkdownContent content={"```\ndocker compose --profile n-control build --no-cache frontend\n```"} />,
    );
    const pre = container.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre?.className).toContain("overflow-x-auto");
    // The <code> in the block renders without the inline pill background — the box
    // is the <pre>, not the line.
    const code = pre?.querySelector("code");
    expect(code?.className).not.toContain("rounded-sm");
  });

  // Operator request 28.11.2026 ("easy to read, calm for the eyes"): code is
  // reading content, not a signal. Inline code and fenced blocks read in the
  // neutral text tone; the accent stays for links and the h1 step only.
  it("renders inline code and code blocks in the neutral text tone, not the accent", () => {
    const { container } = render(
      <MarkdownContent content={"Run `make test` now.\n\n```\nnpm run build\n```"} />,
    );
    const pre = container.querySelector("pre") as HTMLElement;
    const blockCode = pre.querySelector("code") as HTMLElement;
    const inline = Array.from(container.querySelectorAll("code")).find(
      (c) => !pre.contains(c),
    ) as HTMLElement;
    expect(inline).toBeTruthy();
    for (const el of [pre, blockCode, inline]) {
      expect(el.style.color).not.toContain("--color-accent");
      expect(el.style.color).toBe("var(--color-text-primary)");
    }
    // The inline pill keeps a NEUTRAL veil so it still reads as code — the
    // hover grey, never an accent tint (chat elements redesign 01.12.2026).
    expect(inline.style.background).not.toContain("accent");
    expect(inline.style.background).toContain("--color-bg-hover");
  });

  it("a blockquote is a neutral left rule — no coloured box, no fill, not italic (chat elements 01.12.2026)", () => {
    const { container } = render(<MarkdownContent content={"> quoted line"} />);
    const bq = container.querySelector("blockquote") as HTMLElement;
    expect(bq.style.background).toBe("");
    expect(bq.style.border).toBe("");
    expect(bq.style.borderLeft).toContain("2px solid");
    expect(bq.style.borderLeft).not.toContain("accent");
    expect(bq.className).not.toContain("italic");
  });
});
