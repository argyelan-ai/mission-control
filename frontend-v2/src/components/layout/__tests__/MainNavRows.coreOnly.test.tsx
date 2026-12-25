/**
 * One chat view: the Chat row's number counts only what its own list shows
 * (the chats of the core); what waits among the older chats is the number on
 * "Older chats". The Chat row opens the start page, not the last (old) chat.
 * With the core off everything is as before.
 */
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { resolveLayout } from "@/lib/navLayout";
import { MainNavRows } from "../MainNavRows";

const state = vi.hoisted(() => ({ coreOn: true, waiting: [] as unknown[], olderWaiting: 2, olderCount: 3 }));

vi.mock("../JobsBlock", () => ({ JobsBlock: () => null, useRunningModels: () => null }));
vi.mock("next/navigation", () => ({ usePathname: () => "/sessions" }));
vi.mock("@/hooks/useWaitingCount", () => ({ useWaitingCount: () => 5 }));
vi.mock("../useLiveSteps", () => ({ useLiveWaiting: () => new Map() }));
vi.mock("@/hooks/useRecentChats", () => ({ useRecentChats: () => [{ kind: "agent", id: "old-agent" }] }));
vi.mock("../useChatList", () => ({
  useChatList: () => ({ waiting: state.waiting, today: [], earlier: [], waitingCount: 5, loaded: true, coreOn: state.coreOn, olderWaiting: state.olderWaiting, olderCount: state.olderCount }),
}));
vi.mock("@/hooks/useNavLayout", () => ({
  useNavLayout: () => ({ layout: resolveLayout({ v: 1, main: ["chat", "older-chats"], more: [] }) }),
}));

describe("MainNavRows — the core runs", () => {
  it("the Chat row counts the core list's waiting chats (0 here), Older chats counts what waits there, and Chat opens the start page", () => {
    state.coreOn = true;
    state.waiting = [];
    render(<MainNavRows />);
    const chat = document.querySelector('[data-tab="chat"]') as HTMLAnchorElement;
    const older = document.querySelector('[data-tab="older-chats"]') as HTMLAnchorElement;
    expect(chat.getAttribute("href")).toBe("/sessions");
    expect(chat.querySelector('[data-testid="main-nav-badge"]')).toBeNull();
    expect(older.getAttribute("href")).toBe("/older-chats");
    expect(older.querySelector('[data-testid="main-nav-badge"]')?.textContent).toBe("2");
  });

  it("a waiting chat of the core is counted on the Chat row", () => {
    state.coreOn = true;
    state.waiting = [{ key: "chat:c-1" }];
    render(<MainNavRows />);
    expect(document.querySelector('[data-tab="chat"] [data-testid="main-nav-badge"]')?.textContent).toBe("1");
  });
});

describe("MainNavRows — nothing older", () => {
  it("leaves the Older chats row out when there is nothing in it", () => {
    state.coreOn = true;
    state.olderCount = 0;
    render(<MainNavRows />);
    expect(document.querySelector('[data-tab="older-chats"]')).toBeNull();
    state.olderCount = 3;
  });
});

describe("MainNavRows — the core is not running", () => {
  it("the Chat row leads into the last chat and never carries the inbox's number", () => {
    state.coreOn = false;
    state.olderWaiting = 0;
    state.waiting = [];
    render(<MainNavRows />);
    const chat = document.querySelector('[data-tab="chat"]') as HTMLAnchorElement;
    expect(chat.getAttribute("href")).toContain("agent=old-agent");
    // The inbox's 5 (For you + journeys) is not a chat of this list.
    expect(chat.querySelector('[data-testid="main-nav-badge"]')).toBeNull();
    expect(screen.queryByText("0")).toBeNull();
  });

  it("the old list's waiting rows are the Chat row's number", () => {
    state.coreOn = false;
    state.waiting = [{ key: "head:r1" }, { key: "agent:a1" }];
    render(<MainNavRows />);
    expect(document.querySelector('[data-tab="chat"] [data-testid="main-nav-badge"]')?.textContent).toBe("2");
    state.waiting = [];
  });
});
