/**
 * The new chats list (`/chats`) is the entry behind an open chat: a chat
 * opened from it goes back to it (router.back), so the back arrow and the
 * phone's edge swipe never land on the old sessions page.
 */
import { describe, expect, it } from "vitest";
import { CHATS_HREF, cameFromChatList, noteRoute } from "@/lib/chatHistory";

describe("cameFromChatList", () => {
  it("is true for a chat opened from the new chats list", () => {
    noteRoute(CHATS_HREF);
    noteRoute("/chat?id=c1");
    expect(cameFromChatList()).toBe(true);
  });
  it("is false for a chat opened from another page", () => {
    noteRoute("/runtimes");
    noteRoute("/chat?id=c2");
    expect(cameFromChatList()).toBe(false);
  });
  it("is false for a chat opened from another chat", () => {
    noteRoute("/chat?id=c1");
    noteRoute("/chat?id=c2");
    expect(cameFromChatList()).toBe(false);
  });
});
