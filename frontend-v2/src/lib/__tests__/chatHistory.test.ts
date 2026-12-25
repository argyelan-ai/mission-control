import { describe, it, expect, afterEach, beforeEach, vi } from "vitest";
import { CHAT_ENTRY_PARAM, chatEntryHref, chatUrl, forgetRoutes, hopTo, isPhoneViewport, noteRoute } from "../chatHistory";

describe("chatHistory — chat URLs", () => {
  it("a chat's own URL names one chat, encoded", () => {
    expect(chatUrl("agent", "a1")).toBe("/sessions?agent=a1");
    expect(chatUrl("group", "g 1")).toBe("/sessions?group=g%201");
    expect(chatUrl("head", "run-9")).toBe("/sessions?head=run-9");
  });

  it("a link from elsewhere carries the entry marker on top of the chat's URL", () => {
    expect(chatEntryHref("head", "run 9")).toBe(`/sessions?head=run%209&${CHAT_ENTRY_PARAM}=1`);
  });
});

describe("chatHistory — phone viewport", () => {
  afterEach(() => {
    delete (window as { matchMedia?: unknown }).matchMedia;
  });

  it("follows the md breakpoint", () => {
    const seen: string[] = [];
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (q: string) => { seen.push(q); return { matches: true }; },
    });
    expect(isPhoneViewport()).toBe(true);
    expect(seen).toEqual(["(max-width: 767px)"]);
  });

  it("without matchMedia it is not a phone (desktop behaviour is the safe default)", () => {
    expect(isPhoneViewport()).toBe(false);
  });
});

describe("chatHistory — hopTo", () => {
  const router = { push: vi.fn(), replace: vi.fn(), back: vi.fn() };
  const phone = (on: boolean) => {
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: () => ({ matches: on, addEventListener: () => {}, removeEventListener: () => {} }),
    });
  };

  beforeEach(() => {
    router.push.mockClear();
    router.replace.mockClear();
    router.back.mockClear();
    forgetRoutes();
    window.history.replaceState(null, "", "/runtimes");
  });

  afterEach(() => {
    delete (window as { matchMedia?: unknown }).matchMedia;
    window.history.replaceState(null, "", "/");
  });

  it("on the phone a step to another page replaces it", () => {
    phone(true);
    hopTo(router, "/bench");
    expect(router.replace).toHaveBeenCalledWith("/bench");
    expect(router.push).not.toHaveBeenCalled();
    expect(router.back).not.toHaveBeenCalled();
  });

  it("on the phone a step to the overview goes back to it", () => {
    phone(true);
    noteRoute("/chats");
    noteRoute("/runtimes");
    hopTo(router, "/chats");
    expect(router.back).toHaveBeenCalledTimes(1);
    expect(router.replace).not.toHaveBeenCalled();
    expect(router.push).not.toHaveBeenCalled();
  });

  it("on the phone a chat is pushed", () => {
    phone(true);
    hopTo(router, "/chat?id=c1");
    expect(router.push).toHaveBeenCalledWith("/chat?id=c1");
    expect(router.replace).not.toHaveBeenCalled();
    expect(router.back).not.toHaveBeenCalled();
  });

  it("on the desktop everything is pushed", () => {
    phone(false);
    hopTo(router, "/bench");
    expect(router.push).toHaveBeenCalledWith("/bench");
    expect(router.replace).not.toHaveBeenCalled();
    expect(router.back).not.toHaveBeenCalled();
  });
});

describe("chatHistory — direct load", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    sessionStorage.clear();
  });

  it("is false when this tab already held the app: the page before is the app's (back goes there)", async () => {
    vi.resetModules();
    vi.spyOn(performance, "getEntriesByType").mockReturnValue([
      { type: "navigate", name: window.location.href } as unknown as PerformanceEntry,
    ]);
    const first = await import("../chatHistory");
    expect(first.takeDirectLoad()).toBe(true);
    // A second document in the same tab (an address typed while in the app).
    vi.resetModules();
    const second = await import("../chatHistory");
    expect(second.takeDirectLoad()).toBe(false);
  });

  it("is true once, for a document loaded straight at the current URL", async () => {
    vi.resetModules();
    vi.spyOn(performance, "getEntriesByType").mockReturnValue([
      { type: "navigate", name: window.location.href } as unknown as PerformanceEntry,
    ]);
    const { takeDirectLoad } = await import("../chatHistory");
    expect(takeDirectLoad()).toBe(true);
    expect(takeDirectLoad()).toBe(false);
  });

  it("a reload or a back/forward load is not a direct load", async () => {
    for (const type of ["reload", "back_forward"]) {
      vi.resetModules();
      vi.spyOn(performance, "getEntriesByType").mockReturnValue([
        { type, name: window.location.href } as unknown as PerformanceEntry,
      ]);
      const { takeDirectLoad } = await import("../chatHistory");
      expect(takeDirectLoad()).toBe(false);
    }
  });

  it("a document that started on another page is not a direct load of this one", async () => {
    vi.resetModules();
    vi.spyOn(performance, "getEntriesByType").mockReturnValue([
      { type: "navigate", name: "http://example.test/" } as unknown as PerformanceEntry,
    ]);
    const { takeDirectLoad } = await import("../chatHistory");
    expect(takeDirectLoad()).toBe(false);
  });
});

