/**
 * The draft's first line into a chat of the core: a repeat of the same line
 * (an answer that was lost) carries the same message id, so the core stores
 * it once. Another line, or the same line once the caller heard it went
 * through (`forgetCoreSend`), is new.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const sent = vi.hoisted(() => ({ ids: [] as string[], fail: true, messages: [] as unknown[], uploads: [] as File[] }));
vi.mock("@/lib/chatCore/transport", () => ({
  httpTransport: () => ({
    send: async (m: { messageId: string }) => {
      sent.ids.push(m.messageId);
      sent.messages.push(m);
      if (sent.fail) throw new Error("timeout");
    },
    upload: async (file: File) => {
      sent.uploads.push(file);
      return { id: `att-${sent.uploads.length}`, name: file.name, mime: file.type };
    },
  }),
}));
import { forgetCoreSend, sendIntoCoreChat } from "@/lib/coreChatStart";

describe("sendIntoCoreChat — one message, however often it is tried", () => {
  beforeEach(() => {
    sent.ids = [];
    sent.fail = true;
    sent.messages = [];
    sent.uploads = [];
  });

  it("the same line into the same chat after a lost answer: the same message id", async () => {
    await sendIntoCoreChat("c1", "hello").catch(() => {});
    await sendIntoCoreChat("c1", "hello").catch(() => {});
    expect(sent.ids).toHaveLength(2);
    expect(sent.ids[0]).toBe(sent.ids[1]);
  });

  it("other words or another chat: a new id; once the caller heard it went through, the same words again are a new message", async () => {
    await sendIntoCoreChat("c2", "one").catch(() => {});
    await sendIntoCoreChat("c2", "two").catch(() => {});
    await sendIntoCoreChat("c3", "one").catch(() => {});
    expect(new Set(sent.ids).size).toBe(3);
    sent.fail = false;
    await sendIntoCoreChat("c4", "same");
    forgetCoreSend("c4", "same");
    await sendIntoCoreChat("c4", "same");
    expect(sent.ids[3]).not.toBe(sent.ids[4]);
  });

  it("a send that succeeded after the caller gave up (nothing forgotten): the repeat carries the same id, and its picture is not uploaded again", async () => {
    sent.fail = false;
    const file = new File(["x"], "late.png", { type: "image/png" });
    const files = [{ path: "/refs/a/late.png", file }];
    const body = "late one\n[Anhang: /refs/a/late.png]";
    await sendIntoCoreChat("c6", body, files); // arrived, but the caller had stopped waiting
    await sendIntoCoreChat("c6", body, files); // the person's second press
    expect(sent.ids[0]).toBe(sent.ids[1]);
    expect(sent.uploads).toEqual([file]);
    expect(sent.messages[1]).toMatchObject({ attachments: [{ id: "att-1" }] });
  });

  it("a picture of the draft goes into the chat as its attachment; its line leaves the text", async () => {
    sent.fail = false;
    const file = new File(["x"], "two-colours.png", { type: "image/png" });
    await sendIntoCoreChat("c5", "look at it\n[Anhang: /refs/a/two-colours.png]\n[Anhang: /refs/a/other.png]", [{ path: "/refs/a/two-colours.png", file }]);
    expect(sent.uploads).toEqual([file]);
    expect(sent.messages[0]).toMatchObject({
      text: "look at it\n[Anhang: /refs/a/other.png]",
      attachments: [{ id: "att-1", name: "two-colours.png" }],
    });
  });
});
