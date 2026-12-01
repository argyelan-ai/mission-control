import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MarkdownContent } from "./MarkdownContent";

/**
 * Operator-Befund 01.09.2026: "Tabellen werden nicht korrekt gerendert" und
 * "Ueberschriften bitte farblich unterscheiden wie in Claude Code".
 *
 * Tabellen sind GitHub-Markdown (GFM) — ohne das Plugin gibt react-markdown
 * die Pipe-Zeilen als Fliesstext aus. Genau das passierte hier.
 */
describe("MarkdownContent", () => {
  it("rendert eine Markdown-Tabelle als Tabelle", () => {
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

  it("rendert durchgestrichenen Text und Aufgabenlisten (GFM)", () => {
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

  // Operator-Befund 19.09.2026 (iPhone, nach #634): ein gefencer Block OHNE
  // Language-Tag lief bisher in den Inline-Zweig — kein eigener Scroller, und
  // `white-space: pre` im <pre> verhindert jeden Umbruch, selbst bei Zeilen
  // nur mit Leerzeichen. Das <pre> wurde 194px breiter als das Transkript und
  // schob den ganzen Chat seitwaerts (playwright/chat-transcript-width.mjs
  // misst das Layout; dieser Test pinnt den Contract an der Komponente).
  it("gibt gefencen Bloecken ohne Language-Tag einen eigenen Scroller aufs pre", () => {
    const { container } = render(
      <MarkdownContent content={"```\ndocker compose --profile n-control build --no-cache frontend\n```"} />,
    );
    const pre = container.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre?.className).toContain("overflow-x-auto");
    // Das <code> im Block rendert ohne Inline-Pill-Hintergrund — der Kasten
    // ist das <pre>, nicht die Zeile.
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
