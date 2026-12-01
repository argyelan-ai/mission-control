/**
 * messageJump — the link a search hit opens, and the record lookup that
 * turns the hit's event id into the row the chat view renders.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { carryJumpParams, findRecordMessage, jumpOf, messageHitHref, withoutJumpParams } from "./messageJump";
import { fetchSessionHistory } from "./useRecordChat";

const requestMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", () => ({ request: requestMock }));

function row(id: string, uuid: string, sessionId = "s1") {
  return { id, seq: 1, sessionId, event: { kind: "message", uuid, role: "assistant", text: "x", ts: "2026-11-02T10:00:00Z" } };
}

beforeEach(() => requestMock.mockReset());

describe("messageHitHref / jumpOf / carry / without", () => {
  it("adds the message, its chat and its session to the chat link", () => {
    const href = messageHitHref("/sessions?agent=a1&from=link", { eventId: "e1", chatId: "c1", sessionId: "s9" });
    expect(href).toBe("/sessions?agent=a1&from=link&msg=e1&msgChat=c1&msgSession=s9");
    expect(jumpOf(new URLSearchParams(href.split("?")[1]))).toEqual({ eventId: "e1", chatId: "c1", sessionId: "s9" });
  });

  it("a hit without an event id keeps the plain chat link", () => {
    expect(messageHitHref("/sessions?agent=a1", { eventId: null, chatId: "c1" })).toBe("/sessions?agent=a1");
    expect(jumpOf(new URLSearchParams("agent=a1"))).toBeNull();
  });

  it("the page's own URL rewrite keeps the jump; dropping it keeps the rest", () => {
    const params = new URLSearchParams("agent=a1&from=link&msg=e1&msgChat=c1");
    expect(carryJumpParams("/sessions?agent=a1", params)).toBe("/sessions?agent=a1&msg=e1&msgChat=c1");
    expect(withoutJumpParams("agent=a1&chat=c2&msg=e1&msgChat=c2&msgSession=s1")).toBe("agent=a1&chat=c2");
  });
});

describe("findRecordMessage", () => {
  it("reads only messages of the hit's session and returns the row's uuid", async () => {
    requestMock.mockResolvedValueOnce({ events: [row("e0", "u0"), row("e1", "u1", "s-old")], hasMore: false });
    await expect(findRecordMessage("c1", "e1", "s-old")).resolves.toEqual({ uuid: "u1", sessionId: "s-old" });
    const url = String(requestMock.mock.calls[0][0]);
    expect(url).toContain("/api/v1/chat-record/chats/c1/history?");
    expect(url).toContain("kind=message");
    expect(url).toContain("sessionId=s-old");
    expect(url).not.toContain("before=");
  });

  it("pages back from the oldest row until it finds the hit", async () => {
    requestMock
      .mockResolvedValueOnce({ events: [row("e5", "u5"), row("e6", "u6")], hasMore: true })
      .mockResolvedValueOnce({ events: [row("e1", "u1"), row("e2", "u2")], hasMore: false });
    await expect(findRecordMessage("c1", "e1", null)).resolves.toEqual({ uuid: "u1", sessionId: "s1" });
    expect(String(requestMock.mock.calls[1][0])).toContain("before=e5");
  });

  it("not there → null; and it stops after the page cap", async () => {
    requestMock.mockResolvedValue({ events: [row("x", "ux")], hasMore: true });
    await expect(findRecordMessage("c1", "e1", null)).resolves.toBeNull();
    expect(requestMock).toHaveBeenCalledTimes(5);
  });
});

describe("fetchSessionHistory (an earlier session, read only)", () => {
  it("reads further back until the hit is in it, oldest first", async () => {
    requestMock
      .mockResolvedValueOnce({ events: [row("e5", "u5"), row("e6", "u6")], hasMore: true, chat: { id: "c1", title: "t", harness: null, model: null } })
      .mockResolvedValueOnce({ events: [row("e1", "u1"), row("e2", "u2")], hasMore: true });
    const page = await fetchSessionHistory("c1", "s-old", "e1");
    expect(page.events.map((r) => r.id)).toEqual(["e1", "e2", "e5", "e6"]);
    expect(requestMock).toHaveBeenCalledTimes(2);
    expect(String(requestMock.mock.calls[0][0])).toContain("sessionId=s-old");
    expect(String(requestMock.mock.calls[1][0])).toContain("before=e5");
  });
});
