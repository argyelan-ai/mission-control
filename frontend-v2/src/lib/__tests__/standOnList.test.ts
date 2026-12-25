/** The chat list written beneath a page without rendering it (lib/chatHistory.ts). */
import { afterEach, describe, expect, it, vi } from "vitest";
import { CHATS_HREF, LIST_BEHIND, onListBehind, standOnList } from "../chatHistory";

afterEach(() => {
  window.history.replaceState(null, "", "/");
  vi.restoreAllMocks();
});

describe("standOnList", () => {
  it("turns the current entry into the list and puts the page on top: one entry more, nothing rendered", () => {
    window.history.replaceState({ __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: ["t"] }, "", "/chat?id=c1&enter=1");
    const before = window.history.length;
    const replace = vi.spyOn(window.history, "replaceState");
    const push = vi.spyOn(window.history, "pushState");
    standOnList("/chat?id=c1");
    expect(window.history.length).toBe(before + 1);
    expect(window.location.pathname + window.location.search).toBe("/chat?id=c1");
    // The list entry keeps the router's marker, so Next's patched replaceState
    // passes it through untouched (no route change, no frame of the list).
    const [listState, , listUrl] = replace.mock.calls[0];
    expect(listUrl).toBe(CHATS_HREF);
    expect(listState).toMatchObject({ __NA: true, [LIST_BEHIND]: true });
    // The page on top carries no marker of its own: Next applies its URL.
    const [topState, , topUrl] = push.mock.calls[0];
    expect(topUrl).toBe("/chat?id=c1");
    expect(topState).not.toHaveProperty(LIST_BEHIND);
    expect(topState).not.toHaveProperty("__NA");
  });

  it("back onto that entry asks the app for the list and keeps the router out of it", () => {
    const seen = vi.fn();
    const off = onListBehind(seen);
    const next = vi.fn();
    window.addEventListener("popstate", next);
    window.dispatchEvent(new PopStateEvent("popstate", { state: { __NA: true, [LIST_BEHIND]: true } }));
    expect(seen).toHaveBeenCalledTimes(1);
    expect(next).not.toHaveBeenCalled();
    // Any other entry is the router's.
    window.dispatchEvent(new PopStateEvent("popstate", { state: { __NA: true } }));
    expect(seen).toHaveBeenCalledTimes(1);
    expect(next).toHaveBeenCalledTimes(1);
    window.removeEventListener("popstate", next);
    off();
  });
});

describe("standOnList — once per arrival", () => {
  it("a second call for the same page adds no second list", () => {
    window.history.replaceState({ __NA: true }, "", "/chat?id=c2&enter=1");
    const before = window.history.length;
    standOnList("/chat?id=c2");
    standOnList("/chat?id=c2");
    expect(window.history.length).toBe(before + 1);
  });
});

describe("standOnList — before the router wrote its state", () => {
  it("still marks the list entry as the router's, so the router never navigates to it", () => {
    window.history.replaceState(null, "", "/runtimes");
    const replace = vi.spyOn(window.history, "replaceState");
    standOnList("/runtimes");
    expect(replace.mock.calls[0][0]).toMatchObject({ __NA: true, [LIST_BEHIND]: true });
  });
});
