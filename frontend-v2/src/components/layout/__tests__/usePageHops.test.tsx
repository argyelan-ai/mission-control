/**
 * One way back on the phone (operator picture 25.12.2026, `eine-uebersicht`):
 * from the overview (`/chats`) to a page, then the back arrow or the system's
 * edge swipe (browser back, which no script can stop in an installed app)
 * lands on the overview. So the entry beneath a page is always the overview:
 * a link from one page to another page replaces the entry instead of piling a
 * second page on it, and the back arrow pops instead of pushing a copy.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn(), back: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("../useNavBadges", () => ({ useNavBadges: () => ({ waiting: 0, olderWaiting: 0, inbox: 0 }) }));
vi.mock("@/hooks/useNavLayout", () => ({ useNavLayout: () => ({ layout: { main: [], more: [], off: [] } }) }));

import { usePageHops } from "../usePageHops";
import { BackToOverview } from "../BackToOverview";
import { forgetRoutes, leaveForOverview, noteRoute, pageHop } from "@/lib/chatHistory";

function phone(on: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: () => ({ matches: on, addEventListener: () => {}, removeEventListener: () => {} }),
  });
}

/** How this document was loaded (jsdom's `performance` has no navigation entries). */
function loadedAs(type: string) {
  Object.defineProperty(performance, "getEntriesByType", { configurable: true, value: () => [{ type }] });
}

beforeEach(() => {
  phone(true);
  forgetRoutes();
});

afterEach(() => {
  delete (window as { matchMedia?: unknown }).matchMedia;
  delete (performance as { getEntriesByType?: unknown }).getEntriesByType;
  window.history.replaceState(null, "", "/");
  router.replace.mockClear();
  router.push.mockClear();
  router.back.mockClear();
  vi.restoreAllMocks();
});

describe("pageHop — how a link moves on the phone", () => {
  it("from the overview everything is pushed: the overview stays beneath", () => {
    expect(pageHop("/chats", "/runtimes")).toBe("push");
    expect(pageHop("/chats", "/chat?id=c1")).toBe("push");
  });

  it("from a page to another page it replaces: the overview stays the entry beneath", () => {
    expect(pageHop("/runtimes", "/bench")).toBe("replace");
    expect(pageHop("/more", "/inbox")).toBe("replace");
    expect(pageHop("/chat?id=c1", "/runtimes")).toBe("replace");
  });

  it("a step into the same page (a detail) and a chat are pushed: back returns to the page", () => {
    expect(pageHop("/tasks", "/tasks/42")).toBe("push");
    expect(pageHop("/settings", "/settings/navigation")).toBe("push");
    expect(pageHop("/inbox", "/chat?id=c1")).toBe("push");
    expect(pageHop("/inbox", "/sessions?agent=a1&enter=1")).toBe("push");
  });

  it("a link to the overview from a page goes back to it, never a second copy on top", () => {
    expect(pageHop("/runtimes", "/chats")).toBe("overview");
  });

  it("another origin is not the app's business", () => {
    expect(pageHop("/runtimes", "https://example.test/x")).toBe("push");
  });
});

describe("leaveForOverview — the back arrow", () => {
  it("pops when the app showed the overview (or any page) before: never a second overview", () => {
    noteRoute("/chats");
    noteRoute("/runtimes");
    leaveForOverview(router, "/runtimes");
    expect(router.back).toHaveBeenCalledTimes(1);
    expect(router.replace).not.toHaveBeenCalled();
    expect(router.push).not.toHaveBeenCalled();
  });

  it("after a reload the history is in place: it pops too", () => {
    noteRoute("/runtimes");
    loadedAs("reload");
    window.history.pushState({}, "", "/runtimes");
    leaveForOverview(router, "/runtimes");
    expect(router.back).toHaveBeenCalledTimes(1);
  });

  it("with nothing of the app behind, the overview takes the page's place (replace, not push)", () => {
    noteRoute("/runtimes");
    loadedAs("navigate");
    leaveForOverview(router, "/runtimes");
    expect(router.replace).toHaveBeenCalledWith("/chats", { scroll: false });
    expect(router.back).not.toHaveBeenCalled();
  });

  it("the arrow button does it, and a chat's own back wins where it has one", async () => {
    noteRoute("/chats");
    noteRoute("/runtimes");
    window.history.replaceState(null, "", "/runtimes");
    const own = vi.fn();
    const { rerender } = render(<BackToOverview />);
    await userEvent.click(screen.getByTestId("back-to-overview"));
    expect(router.back).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("back-to-overview")).toHaveAccessibleName("backToOverview");
    rerender(<BackToOverview onBack={own} />);
    await userEvent.click(screen.getByTestId("back-to-overview"));
    expect(own).toHaveBeenCalledTimes(1);
    expect(router.back).toHaveBeenCalledTimes(1);
  });
});

describe("usePageHops — links on the phone", () => {
  function page(path: string, href: string) {
    window.history.replaceState(null, "", path);
    renderHook(() => usePageHops());
    render(
      <a href={href} data-testid="link">
        go
      </a>,
    );
    return screen.getByTestId("link");
  }

  it("a link from a page to another page replaces the entry (the overview stays beneath)", async () => {
    const link = page("/runtimes", "/bench?x=1");
    const seen: boolean[] = [];
    document.addEventListener("click", (e) => seen.push(e.defaultPrevented), { once: true });
    await userEvent.click(link);
    expect(router.replace).toHaveBeenCalledWith("/bench?x=1");
    expect(seen).toEqual([true]);
  });

  it("a link to the overview from a page pops back to it", async () => {
    noteRoute("/chats");
    noteRoute("/runtimes");
    await userEvent.click(page("/runtimes", "/chats"));
    expect(router.back).toHaveBeenCalledTimes(1);
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("leaves links alone on the overview, into a chat, into the same page and on the desktop", async () => {
    await userEvent.click(page("/chats", "/runtimes"));
    expect(router.replace).not.toHaveBeenCalled();
    document.body.innerHTML = "";
    await userEvent.click(page("/inbox", "/chat?id=c1"));
    expect(router.replace).not.toHaveBeenCalled();
    document.body.innerHTML = "";
    phone(false);
    await userEvent.click(page("/runtimes", "/bench"));
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("leaves a click with a modifier key to the browser", () => {
    const link = page("/runtimes", "/bench");
    const seen: boolean[] = [];
    const swallow = (e: Event) => {
      seen.push((e as MouseEvent).defaultPrevented);
      e.preventDefault();
    };
    document.addEventListener("click", swallow);
    try {
      fireEvent.click(link, { metaKey: true });
      fireEvent.click(link, { ctrlKey: true });
      fireEvent.click(link, { shiftKey: true });
    } finally {
      document.removeEventListener("click", swallow);
    }
    expect(seen).toEqual([false, false, false]);
    expect(router.replace).not.toHaveBeenCalled();
    expect(router.push).not.toHaveBeenCalled();
    expect(router.back).not.toHaveBeenCalled();
  });

  it("leaves a link with target=_blank or download to the browser", () => {
    const link = page("/runtimes", "/bench");
    const seen: boolean[] = [];
    const swallow = (e: Event) => {
      seen.push((e as MouseEvent).defaultPrevented);
      e.preventDefault();
    };
    document.addEventListener("click", swallow);
    try {
      link.setAttribute("target", "_blank");
      fireEvent.click(link);
      link.removeAttribute("target");
      link.setAttribute("download", "");
      fireEvent.click(link);
    } finally {
      document.removeEventListener("click", swallow);
    }
    expect(seen).toEqual([false, false]);
    expect(router.replace).not.toHaveBeenCalled();
    expect(router.push).not.toHaveBeenCalled();
    expect(router.back).not.toHaveBeenCalled();
  });
});
