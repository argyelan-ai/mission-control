import { describe, expect, it } from "vitest";
import { RESTORE_MS, lastPageCookie, restorable, startTarget } from "@/lib/appStart";

const now = Date.parse("2026-12-24T20:00:00Z");

describe("restorable — which address a start may bring back", () => {
  it("keeps an address of the app, without the entry and jump markers", () => {
    expect(restorable("/chat?id=c1&enter=1&msg=m9")).toBe("/chat?id=c1");
    expect(restorable("/runtimes")).toBe("/runtimes");
    expect(restorable("/settings?section=navigation")).toBe("/settings?section=navigation");
  });

  it("never login, setup, the start itself or a draft", () => {
    for (const url of ["/login", "/login?next=%2Fchat", "/setup", "/", "/sessions?new=1", "/sessions?agent=a1&pick=1"]) {
      expect(restorable(url)).toBeNull();
    }
  });

  it("never an address outside the app", () => {
    for (const url of ["//evil.example/x", "https://evil.example/", "javascript:alert(1)", "", "chat"]) {
      expect(restorable(url)).toBeNull();
    }
  });
});

describe("startTarget — where the app opens", () => {
  it("opens the chat list without a remembered page", () => {
    expect(startTarget(undefined, now)).toBe("/chats");
    expect(startTarget("garbage", now)).toBe("/chats");
  });

  it("brings back the page left less than 30 minutes ago", () => {
    expect(startTarget(lastPageCookie("/chat?id=c1", now - 29 * 60_000), now)).toBe("/chat?id=c1");
  });

  it("opens the list when the page was left 30 minutes ago or more", () => {
    expect(startTarget(lastPageCookie("/chat?id=c1", now - RESTORE_MS), now)).toBe("/chats");
  });

  it("does not trust a cookie: an address outside the app or a time ahead opens the list", () => {
    expect(startTarget(`${now - 1000}|${encodeURIComponent("//evil.example")}`, now)).toBe("/chats");
    expect(startTarget(lastPageCookie("/runtimes", now + 60_000), now)).toBe("/chats");
  });

  it("is one constant: 30 minutes", () => {
    expect(RESTORE_MS).toBe(30 * 60_000);
  });
});
