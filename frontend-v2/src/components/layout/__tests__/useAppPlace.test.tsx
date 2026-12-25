/** Where the app stands, for the next start (lib/appStart.ts) and for back. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";

const router = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));

import { useAppPlace } from "../useAppPlace";
import { LAST_PAGE_COOKIE, startTarget } from "@/lib/appStart";
import { LIST_BEHIND } from "@/lib/chatHistory";

const last = () => {
  const raw = document.cookie.split("; ").find((c) => c.startsWith(`${LAST_PAGE_COOKIE}=`));
  return raw ? raw.slice(LAST_PAGE_COOKIE.length + 1) : undefined;
};

afterEach(() => {
  document.cookie = `${LAST_PAGE_COOKIE}=; path=/; max-age=0`;
  window.history.replaceState(null, "", "/");
  router.replace.mockClear();
});

describe("useAppPlace", () => {
  it("remembers the page on screen, without the entry marker", () => {
    window.history.replaceState(null, "", "/chat?id=c1&enter=1");
    renderHook(() => useAppPlace("/chat"));
    expect(startTarget(last(), Date.now())).toBe("/chat?id=c1");
  });

  it("remembers again when the app goes to the background (the moment before iOS may end it)", () => {
    window.history.replaceState(null, "", "/runtimes");
    renderHook(() => useAppPlace("/runtimes"));
    window.history.replaceState(null, "", "/runtimes?tab=2");
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
    expect(startTarget(last(), Date.now())).toBe("/runtimes?tab=2");
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  });

  it("forgets on the draft: a start never brings back the page before it", () => {
    window.history.replaceState(null, "", "/runtimes");
    const { rerender } = renderHook(({ p }) => useAppPlace(p), { initialProps: { p: "/runtimes" } });
    window.history.replaceState(null, "", "/sessions?new=1");
    rerender({ p: "/sessions" });
    expect(startTarget(last(), Date.now())).toBe("/chats");
  });

  it("back onto a list written beneath shows the list", () => {
    renderHook(() => useAppPlace("/chat"));
    window.dispatchEvent(new PopStateEvent("popstate", { state: { __NA: true, [LIST_BEHIND]: true } }));
    expect(router.replace).toHaveBeenCalledWith("/chats", { scroll: false });
  });
});
