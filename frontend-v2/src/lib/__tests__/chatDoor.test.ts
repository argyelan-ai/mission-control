/**
 * lib/chatDoor — the one place that says which view a chat opens in. A chat
 * in the chat core opens in the new view; every other chat where it always
 * opened.
 */
import { describe, expect, it } from "vitest";
import { chatDoorHref, chatNamedBy, coreDoorFor, coreViewHref, newestCoreChat, todaysChatHref, type DoorChat } from "../chatDoor";

const own: DoorChat = { id: "d-1", agentDefault: true, legacyAgentId: "a1", core: false };
const further: DoorChat = { id: "c-2", agentDefault: false, legacyAgentId: "a1", core: false };
const inCore: DoorChat = { id: "c-3", agentDefault: false, legacyAgentId: "a1", core: true };
const ownInCore: DoorChat = { id: "d-2", agentDefault: true, legacyAgentId: "a2", core: true };

describe("chatDoor", () => {
  it("the new view's address carries the chat id, encoded", () => {
    expect(coreViewHref("c 3/x")).toBe("/chat?id=c%203%2Fx");
  });

  it("today's address: the agent row for its own chat, `&chat=` for a further one, none without an agent", () => {
    expect(todaysChatHref(own)).toBe("/sessions?agent=a1");
    expect(todaysChatHref(further)).toBe("/sessions?agent=a1&chat=c-2");
    expect(todaysChatHref({ ...further, legacyAgentId: null })).toBeNull();
  });

  it("a chat in the core opens in the new view; any other chat (or an answer without `core`) where it did", () => {
    expect(chatDoorHref(inCore)).toBe("/chat?id=c-3");
    expect(chatDoorHref(ownInCore)).toBe("/chat?id=d-2");
    expect(chatDoorHref(further)).toBe("/sessions?agent=a1&chat=c-2");
    expect(chatDoorHref({ id: "c-9", agentDefault: false, legacyAgentId: "a1" })).toBe("/sessions?agent=a1&chat=c-9");
  });

  it("an old-view address names its chat: `&chat=` that chat, the agent alone its own chat", () => {
    const chats = [own, further, inCore, ownInCore];
    expect(chatNamedBy(chats, "a1", "c-3")).toBe(inCore);
    expect(chatNamedBy(chats, "a1", null)).toBe(own);
    expect(chatNamedBy(chats, "a2", null)).toBe(ownInCore);
    expect(chatNamedBy(chats, "a9", null)).toBeUndefined();
  });

  it("an old-view address of a core chat goes on to the new view; of any other chat it stays", () => {
    const chats = [own, further, inCore, ownInCore];
    expect(coreDoorFor(chats, "a1", "c-3")).toBe("/chat?id=c-3");
    expect(coreDoorFor(chats, "a2", null)).toBe("/chat?id=d-2");
    expect(coreDoorFor(chats, "a1", "c-2")).toBeNull();
    expect(coreDoorFor(chats, "a1", null)).toBeNull();
    expect(coreDoorFor(chats, "a1", "gone")).toBeNull();
    expect(coreDoorFor([], "a1", null)).toBeNull();
  });
});

describe("newestCoreChat — where the start page goes", () => {
  it("is the core chat with the latest activity (else creation); archived and outside-the-core chats never", () => {
    const chats = [
      { id: "a", core: true, lastActivityAt: "2026-12-20T10:00:00Z" },
      { id: "b", core: true, lastActivityAt: null, createdAt: "2026-12-23T10:00:00Z" },
      { id: "c", core: false, lastActivityAt: "2026-12-24T10:00:00Z" },
      { id: "d", core: true, archived: true, lastActivityAt: "2026-12-24T11:00:00Z" },
    ];
    expect(newestCoreChat(chats)?.id).toBe("b");
  });

  it("is null with no chat in the core", () => {
    expect(newestCoreChat([])).toBeNull();
    expect(newestCoreChat([{ id: "x", core: false }])).toBeNull();
  });
});
