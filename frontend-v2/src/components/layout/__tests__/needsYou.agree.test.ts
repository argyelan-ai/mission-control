/** The Chats badge and the list's "Needs you" group are one count, pinned chats included. */
import { describe, expect, it } from "vitest";
import { liftWaiting, type ChatListEntry } from "@/lib/chatList";
import { needsYouCount } from "@/lib/navBadges";
import { applyRecordFacts } from "../ChatList";

const entry = (key: string, chatId?: string): ChatListEntry => ({ key, kind: "agent", id: "a1", title: key, at: null, state: "idle", href: "/", chatId });

describe("badge = Needs you group", () => {
  const sections = { waiting: [entry("w", "cw")], today: [entry("p", "cp"), entry("t", "ct")], earlier: [entry("e", "ce")] };
  const record = ["cw", "cp", "ct", "ce"].map((id) => ({ id, legacyAgentId: "a1", agentDefault: false, pinned: id === "cp" }));
  const live = new Map<string, string | null>([["p", null], ["e", null], ["w", null]]);

  it("counts a waiting chat that is pinned in the list, once", () => {
    const view = liftWaiting(applyRecordFacts(sections, record, { canWriteRecord: true }), live); // what ChatList draws
    expect(view.pinned).toHaveLength(0); // lifted out of Pinned into Needs you
    expect(view.waiting.map((e) => e.key).sort()).toEqual(["e", "p", "w"]);
    expect(needsYouCount(sections, live)).toBe(view.waiting.length);
  });

  it("agrees while nothing asks", () => {
    const view = liftWaiting(applyRecordFacts(sections, record, { canWriteRecord: true }), new Map());
    expect(needsYouCount(sections, new Map())).toBe(view.waiting.length);
  });
});

it("an agent's own chat of the core gets the menu of a main chat: no Delete the server would refuse", () => {
  const view = applyRecordFacts(
    { waiting: [], today: [entry("chat:d", "d"), entry("chat:f", "f")], earlier: [] },
    [{ id: "d", legacyAgentId: "a1", agentDefault: true, pinned: false }, { id: "f", legacyAgentId: "a1", agentDefault: false, pinned: false }],
    { canWriteRecord: true },
  );
  expect(view.menus.get("chat:d")?.kind).toBe("main");
  expect(view.menus.get("chat:f")?.kind).toBe("further");
});
