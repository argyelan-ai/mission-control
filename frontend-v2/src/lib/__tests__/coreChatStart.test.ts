/**
 * The draft's first line into a chat of the core: a repeat of the same line
 * (an answer that was lost) carries the same message id, so the core stores
 * it once. Another line, or the same line once it went through, is new.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const sent = vi.hoisted(() => ({ ids: [] as string[], fail: true }));
vi.mock("@/lib/chatCore/transport", () => ({
  httpTransport: () => ({
    send: async (m: { messageId: string }) => {
      sent.ids.push(m.messageId);
      if (sent.fail) throw new Error("timeout");
    },
  }),
}));
import { sendIntoCoreChat } from "@/lib/coreChatStart";

describe("sendIntoCoreChat — one message, however often it is tried", () => {
  beforeEach(() => {
    sent.ids = [];
    sent.fail = true;
  });

  it("the same line into the same chat after a lost answer: the same message id", async () => {
    await sendIntoCoreChat("c1", "hello").catch(() => {});
    await sendIntoCoreChat("c1", "hello").catch(() => {});
    expect(sent.ids).toHaveLength(2);
    expect(sent.ids[0]).toBe(sent.ids[1]);
  });

  it("other words or another chat: a new id; once it went through, the same words again are a new message", async () => {
    await sendIntoCoreChat("c2", "one").catch(() => {});
    await sendIntoCoreChat("c2", "two").catch(() => {});
    await sendIntoCoreChat("c3", "one").catch(() => {});
    expect(new Set(sent.ids).size).toBe(3);
    sent.fail = false;
    await sendIntoCoreChat("c4", "same");
    await sendIntoCoreChat("c4", "same");
    expect(sent.ids[3]).not.toBe(sent.ids[4]);
  });
});
