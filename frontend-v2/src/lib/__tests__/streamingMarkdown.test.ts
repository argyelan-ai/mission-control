import { describe, expect, it } from "vitest";
import { closeDanglingMarkdown, splitStableMarkdown } from "@/lib/streamingMarkdown";

describe("closeDanglingMarkdown", () => {
  it("leaves complete markdown untouched", () => {
    const md = "This is **bold**, *italic*, `code` and ~~gone~~.\n\n- one\n- two";
    expect(closeDanglingMarkdown(md)).toBe(md);
  });

  it("closes an open bold run so it renders bold, not as asterisks", () => {
    expect(closeDanglingMarkdown("This is **important")).toBe("This is **important**");
  });

  it("closes before trailing whitespace (a closer after a space would not close)", () => {
    expect(closeDanglingMarkdown("This is **very important ")).toBe("This is **very important**");
  });

  it("drops an opener with nothing after it yet", () => {
    expect(closeDanglingMarkdown("This is **")).toBe("This is ");
    expect(closeDanglingMarkdown("This is *")).toBe("This is ");
  });

  it("closes nested emphasis in the right order", () => {
    expect(closeDanglingMarkdown("**bold and *italic")).toBe("**bold and *italic***");
  });

  it("closes an open italic and strikethrough", () => {
    expect(closeDanglingMarkdown("a *word")).toBe("a *word*");
    expect(closeDanglingMarkdown("a ~~word")).toBe("a ~~word~~");
  });

  it("closes an open inline code span", () => {
    expect(closeDanglingMarkdown("start `npm run")).toBe("start `npm run`");
    expect(closeDanglingMarkdown("start `")).toBe("start ");
  });

  it("does not treat list bullets, lone stars or snake_case as emphasis", () => {
    const md = "* one\n* two with snake_case_name and 2 * 3";
    expect(closeDanglingMarkdown(md)).toBe(md);
  });

  it("ignores markers inside a closed code span", () => {
    expect(closeDanglingMarkdown("use `a**b` here")).toBe("use `a**b` here");
  });

  it("closes an open code fence and leaves its content alone", () => {
    expect(closeDanglingMarkdown("Code:\n\n```ts\nconst a = **b")).toBe("Code:\n\n```ts\nconst a = **b\n```");
  });

  it("keeps a closed code fence and only fixes text after it", () => {
    expect(closeDanglingMarkdown("```\nx * y\n```\n\nand **that")).toBe("```\nx * y\n```\n\nand **that**");
  });

  it("only touches the last block — earlier paragraphs are complete", () => {
    expect(closeDanglingMarkdown("Paragraph with 2 * 3\n\nnew **bold")).toBe("Paragraph with 2 * 3\n\nnew **bold**");
  });

  it("handles empty text", () => {
    expect(closeDanglingMarkdown("")).toBe("");
  });
});

describe("splitStableMarkdown", () => {
  it("splits at the last blank line: finished blocks vs the block being written", () => {
    expect(splitStableMarkdown("One.\n\nTwo.\n\nThree is being wri")).toEqual({
      stable: "One.\n\nTwo.\n\n",
      tail: "Three is being wri",
    });
  });

  it("has no stable part while the first block is still being written", () => {
    expect(splitStableMarkdown("First sentence")).toEqual({ stable: "", tail: "First sentence" });
  });

  it("never splits inside a code fence", () => {
    const md = "Before\n\n```\na\n\nb";
    expect(splitStableMarkdown(md)).toEqual({ stable: "Before\n\n", tail: "```\na\n\nb" });
  });

  it("never splits a list (a loose list renders differently when cut in two)", () => {
    const md = "Intro\n\n1. a\n\n2. b";
    expect(splitStableMarkdown(md)).toEqual({ stable: "Intro\n\n", tail: "1. a\n\n2. b" });
  });

  it("never splits before an indented continuation", () => {
    const md = "Intro\n\n- a\n\n  further";
    expect(splitStableMarkdown(md)).toEqual({ stable: "Intro\n\n", tail: "- a\n\n  further" });
  });

  it("stable + tail is always the whole text", () => {
    const md = "a\n\n```\nx\n```\n\n- l\n\nb **c";
    const { stable, tail } = splitStableMarkdown(md);
    expect(stable + tail).toBe(md);
  });
});
