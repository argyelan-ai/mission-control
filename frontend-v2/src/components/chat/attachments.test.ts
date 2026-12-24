import { describe, it, expect } from "vitest";
import { splitAttachments } from "./attachments";

describe("splitAttachments", () => {
  it("leaves an ordinary message untouched", () => {
    const res = splitAttachments("Hello, how are you?");
    expect(res.text).toBe("Hello, how are you?");
    expect(res.attachments).toEqual([]);
  });

  it("pulls an attachment line out of the text", () => {
    const res = splitAttachments("Was siehst du?\n[Anhang: /mc/chat/rex/2026-08/abc-foto.png]");
    expect(res.text).toBe("Was siehst du?");
    expect(res.attachments).toHaveLength(1);
    expect(res.attachments[0].path).toBe("/mc/chat/rex/2026-08/abc-foto.png");
  });

  it("removes the checksum prefix from the displayed name", () => {
    const res = splitAttachments("[Anhang: /p/0123456789abcdef-Bildschirmfoto.png]");
    expect(res.attachments[0].name).toBe("Bildschirmfoto.png");
  });

  it("recognises images by extension, regardless of case", () => {
    expect(splitAttachments("[Anhang: /p/a.PNG]").attachments[0].isImage).toBe(true);
    expect(splitAttachments("[Anhang: /p/a.heic]").attachments[0].isImage).toBe(true);
    expect(splitAttachments("[Anhang: /p/a.pdf]").attachments[0].isImage).toBe(false);
    expect(splitAttachments("[Anhang: /p/ohneendung]").attachments[0].isImage).toBe(false);
  });

  it("handles several attachments", () => {
    const res = splitAttachments("schau:\n[Anhang: /p/a.png]\n[Anhang: /p/b.pdf]");
    expect(res.text).toBe("schau:");
    expect(res.attachments.map((a) => a.name)).toEqual(["a.png", "b.pdf"]);
  });

  it("allows a message that consists ONLY of attachments", () => {
    const res = splitAttachments("[Anhang: /p/a.png]");
    expect(res.text).toBe("");
    expect(res.attachments).toHaveLength(1);
  });

  it("does NOT trigger mid-sentence", () => {
    // Otherwise every mention of the character sequence would create a tile —
    // also in an agent's answer that talks about it.
    const text = "Write me [Anhang: /p/a.png] in the line";
    expect(splitAttachments(text)).toEqual({ text, attachments: [] });
  });

  it("does NOT trigger on an empty path", () => {
    const text = "[Anhang: ]";
    expect(splitAttachments(text).attachments).toEqual([]);
  });

  it("verkraftet leeren Text", () => {
    expect(splitAttachments("")).toEqual({ text: "", attachments: [] });
  });

  it("turns the line of the chat core (ADR-119) into a tile with the original name", () => {
    const line =
      '[Attachment: /workspace/attachments/f1/say _hi_ _ _x_.png | name "say \\"hi\\" | [x].png" | image/png | 3 bytes | the file lies at this path and is readable]';
    const parsed = splitAttachments(`look\n${line}`);
    expect(parsed.text).toBe("look");
    expect(parsed.attachments).toEqual([
      { path: "/workspace/attachments/f1/say _hi_ _ _x_.png", name: 'say "hi" | [x].png', isImage: true },
    ]);
  });

  it("keeps a line that only looks like it", () => {
    for (const text of ["[Attachment: /x | name broken]", '[Attachment: relative | name "a" | x]', 'say [Attachment: /x | name "a" | b] here']) {
      expect(splitAttachments(text)).toEqual({ text, attachments: [] });
    }
  });
});

