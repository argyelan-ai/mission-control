import { describe, expect, it } from "vitest";
import { closeDanglingMarkdown, splitStableMarkdown } from "./streamingMarkdown";

describe("closeDanglingMarkdown", () => {
  it("leaves complete markdown untouched", () => {
    const md = "Das ist **fett**, *kursiv*, `code` und ~~weg~~.\n\n- eins\n- zwei";
    expect(closeDanglingMarkdown(md)).toBe(md);
  });

  it("closes an open bold run so it renders bold, not as asterisks", () => {
    expect(closeDanglingMarkdown("Das ist **wichtig")).toBe("Das ist **wichtig**");
  });

  it("closes before trailing whitespace (a closer after a space would not close)", () => {
    expect(closeDanglingMarkdown("Das ist **sehr wichtig ")).toBe("Das ist **sehr wichtig**");
  });

  it("drops an opener with nothing after it yet", () => {
    expect(closeDanglingMarkdown("Das ist **")).toBe("Das ist ");
    expect(closeDanglingMarkdown("Das ist *")).toBe("Das ist ");
  });

  it("closes nested emphasis in the right order", () => {
    expect(closeDanglingMarkdown("**fett und *kursiv")).toBe("**fett und *kursiv***");
  });

  it("closes an open italic and strikethrough", () => {
    expect(closeDanglingMarkdown("ein *Wort")).toBe("ein *Wort*");
    expect(closeDanglingMarkdown("ein ~~Wort")).toBe("ein ~~Wort~~");
  });

  it("closes an open inline code span", () => {
    expect(closeDanglingMarkdown("starte `npm run")).toBe("starte `npm run`");
    expect(closeDanglingMarkdown("starte `")).toBe("starte ");
  });

  it("does not treat list bullets, lone stars or snake_case as emphasis", () => {
    const md = "* eins\n* zwei mit snake_case_name und 2 * 3";
    expect(closeDanglingMarkdown(md)).toBe(md);
  });

  it("ignores markers inside a closed code span", () => {
    expect(closeDanglingMarkdown("nutze `a**b` hier")).toBe("nutze `a**b` hier");
  });

  it("closes an open code fence and leaves its content alone", () => {
    expect(closeDanglingMarkdown("Code:\n\n```ts\nconst a = **b")).toBe("Code:\n\n```ts\nconst a = **b\n```");
  });

  it("keeps a closed code fence and only fixes text after it", () => {
    expect(closeDanglingMarkdown("```\nx * y\n```\n\nund **das")).toBe("```\nx * y\n```\n\nund **das**");
  });

  it("only touches the last block — earlier paragraphs are complete", () => {
    expect(closeDanglingMarkdown("Absatz mit 2 * 3\n\nneu **fett")).toBe("Absatz mit 2 * 3\n\nneu **fett**");
  });

  it("handles empty text", () => {
    expect(closeDanglingMarkdown("")).toBe("");
  });
});

describe("splitStableMarkdown", () => {
  it("splits at the last blank line: finished blocks vs the block being written", () => {
    expect(splitStableMarkdown("Eins.\n\nZwei.\n\nDrei wird gera")).toEqual({
      stable: "Eins.\n\nZwei.\n\n",
      tail: "Drei wird gera",
    });
  });

  it("has no stable part while the first block is still being written", () => {
    expect(splitStableMarkdown("Erster Satz")).toEqual({ stable: "", tail: "Erster Satz" });
  });

  it("never splits inside a code fence", () => {
    const md = "Vorher\n\n```\na\n\nb";
    expect(splitStableMarkdown(md)).toEqual({ stable: "Vorher\n\n", tail: "```\na\n\nb" });
  });

  it("never splits a list (a loose list renders differently when cut in two)", () => {
    const md = "Intro\n\n1. a\n\n2. b";
    expect(splitStableMarkdown(md)).toEqual({ stable: "Intro\n\n", tail: "1. a\n\n2. b" });
  });

  it("never splits before an indented continuation", () => {
    const md = "Intro\n\n- a\n\n  weiter";
    expect(splitStableMarkdown(md)).toEqual({ stable: "Intro\n\n", tail: "- a\n\n  weiter" });
  });

  it("stable + tail is always the whole text", () => {
    const md = "a\n\n```\nx\n```\n\n- l\n\nb **c";
    const { stable, tail } = splitStableMarkdown(md);
    expect(stable + tail).toBe(md);
  });
});
