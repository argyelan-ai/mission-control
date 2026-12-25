import { describe, it, expect } from "vitest";
import { appendQuote, quotedPart, splitQuotes, toMarkdownQuote, withQuotes } from "./chatQuote";

describe("toMarkdownQuote", () => {
  it("prefixes every line, keeping blank lines inside the quote", () => {
    expect(toMarkdownQuote("one\n\ntwo")).toBe("> one\n>\n> two");
  });

  it("drops leading and trailing blank lines and CRLF", () => {
    expect(toMarkdownQuote("\n\r\n  first\r\nsecond\n\n")).toBe(">   first\n> second");
  });

  it("is empty for whitespace only", () => {
    expect(toMarkdownQuote(" \n \n")).toBe("");
  });
});

describe("appendQuote", () => {
  it("puts the quote and an empty line into an empty draft", () => {
    expect(appendQuote("", "hi")).toBe("> hi\n\n");
  });

  it("keeps the existing draft and separates it by an empty line", () => {
    expect(appendQuote("my note", "a\nb")).toBe("my note\n\n> a\n> b\n\n");
  });

  it("does not stack blank lines after a draft that already ends in one", () => {
    expect(appendQuote("my note\n\n", "a")).toBe("my note\n\n> a\n\n");
  });

  it("leaves the draft untouched when there is nothing to quote", () => {
    expect(appendQuote("keep", "   ")).toBe("keep");
  });
});

describe("withQuotes", () => {
  it("puts every quote as its own block, an empty line, then the reply", () => {
    expect(withQuotes(["a\n\nb", "c"], "my reply")).toBe("> a\n>\n> b\n\n> c\n\nmy reply");
  });

  it("is the quote alone when nothing is typed, and the text alone without a quote", () => {
    expect(withQuotes(["a"], "")).toBe("> a");
    expect(withQuotes([], "just words")).toBe("just words");
    expect(withQuotes(["  "], "x")).toBe("x");
  });
});

describe("splitQuotes", () => {
  it("takes back exactly what withQuotes put together", () => {
    for (const [quotes, text] of [[["a\n\nb", "c"], "my reply"], [["one"], ""], [["  indented\nline"], "reply\n> later"]] as const)
      expect(splitQuotes(withQuotes([...quotes], text))).toEqual({ quotes: [...quotes], text });
  });

  it("reads an older message that begins with '>' lines the same way", () => {
    expect(splitQuotes(">first\n> second\n\n\nthe reply")).toEqual({ quotes: ["first\nsecond"], text: "the reply" });
  });

  it("leaves a '>' further down, and a text without a quote, as they are", () => {
    expect(splitQuotes("Note:\n> keep this")).toEqual({ quotes: [], text: "Note:\n> keep this" });
    expect(splitQuotes("a > b")).toEqual({ quotes: [], text: "a > b" });
  });

  it("does not cut a quote that runs on into the next line, as Markdown reads it", () => {
    expect(splitQuotes("> a\nstill the quote")).toEqual({ quotes: [], text: "> a\nstill the quote" });
    expect(splitQuotes("> a\n\n> b\nruns on")).toEqual({ quotes: ["a"], text: "> b\nruns on" });
  });

  it("is no quote when the '>' lines hold nothing", () => {
    expect(splitQuotes(">\n> \n\nx")).toEqual({ quotes: [], text: ">\n> \n\nx" });
  });
});

describe("quotedPart", () => {
  it("drops empty lines at either end and is empty for whitespace", () => {
    expect(quotedPart("\r\n\n  a\r\nb \n\n")).toBe("  a\nb ");
    expect(quotedPart(" \n ")).toBe("");
  });
});
