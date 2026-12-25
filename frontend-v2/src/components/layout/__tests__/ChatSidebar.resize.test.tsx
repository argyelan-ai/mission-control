/**
 * The desktop chat column is resizable by its right edge, like a desktop
 * chat app: a separator (W3C APG "window splitter") that drags, steps with
 * the arrow keys, resets on double-click and remembers the width per browser.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

const mem = vi.hoisted(() => {
  const m: Record<string, string> = {};
  Object.defineProperty(globalThis, "localStorage", {
    value: {
      getItem: (k: string) => m[k] ?? null,
      setItem: (k: string, v: string) => {
        m[k] = v;
      },
      removeItem: (k: string) => {
        delete m[k];
      },
      clear: () => {
        for (const k of Object.keys(m)) delete m[k];
      },
    },
    configurable: true,
    writable: true,
  });
  return m;
});

vi.mock("../JobsBlock", () => ({ JobsBlock: () => null, useRunningModels: () => null }));
vi.mock("../useNavBadges", () => ({ useNavBadges: () => ({ waiting: 0, olderWaiting: 0, inbox: 0 }) }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => "/sessions",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/lib/store", () => {
  const state = { setCommandPaletteOpen: vi.fn() };
  return { useAppStore: (sel?: (s: typeof state) => unknown) => (sel ? sel(state) : state) };
});
vi.mock("@/hooks/useWaitingCount", () => ({ useWaitingCount: () => 0 }));
vi.mock("../useChatList", async (orig) => ({
  ...(await orig<typeof import("../useChatList")>()),
  useChatList: () => ({ waiting: [], today: [], earlier: [], waitingCount: 0, loaded: true, coreOn: false, olderWaiting: 0 }),
}));
vi.mock("@/components/voice/live/NavVoiceButton", () => ({ NavVoiceButton: () => null }));
vi.mock("../ChatList", () => ({ ChatList: () => null }));
vi.mock("@/hooks/useRecentChats", () => ({ useRecentChats: () => [] }));
// The rows' layout is not this test's subject: the default, without a server.
vi.mock("@/hooks/useNavLayout", async () => {
  const { resolveLayout } = await import("@/lib/navLayout");
  return { useNavLayout: () => ({ stored: undefined, layout: resolveLayout(undefined), save: () => {} }) };
});
vi.mock("../SidebarFooter", () => ({ default: () => null }));

import { ChatSidebar } from "../ChatSidebar";
import { SIDEBAR_WIDTH_STORAGE_KEY } from "@/lib/sidebarWidth";

const column = () => screen.getByTestId("chat-sidebar");
const width = () => column().style.width;

beforeEach(() => {
  for (const k of Object.keys(mem)) delete mem[k];
  // A wide desktop: the fixed 400 px cap applies.
  Object.defineProperty(window, "innerWidth", { value: 1440, configurable: true, writable: true });
});

describe("chat column resize", () => {
  it("starts at the default width with a labelled, focusable separator on its edge", () => {
    render(<ChatSidebar />);
    expect(width()).toBe("300px");
    const sep = screen.getByRole("separator", { name: "Resize sidebar" });
    expect(sep).toHaveAttribute("aria-orientation", "vertical");
    expect(sep).toHaveAttribute("aria-valuenow", "300");
    expect(sep).toHaveAttribute("aria-valuemin", "224");
    expect(sep).toHaveAttribute("aria-valuemax", "400");
    expect(sep).toHaveAttribute("tabindex", "0");
  });

  it("arrow right widens, arrow left narrows — 16 px a step, remembered", () => {
    render(<ChatSidebar />);
    const sep = screen.getByRole("separator");
    fireEvent.keyDown(sep, { key: "ArrowRight" });
    expect(width()).toBe("316px");
    expect(sep).toHaveAttribute("aria-valuenow", "316");
    expect(mem[SIDEBAR_WIDTH_STORAGE_KEY]).toBe("316");
    fireEvent.keyDown(sep, { key: "ArrowLeft" });
    fireEvent.keyDown(sep, { key: "ArrowLeft" });
    expect(width()).toBe("284px");
  });

  it("Home / End jump to the limits", () => {
    render(<ChatSidebar />);
    const sep = screen.getByRole("separator");
    fireEvent.keyDown(sep, { key: "End" });
    expect(width()).toBe("400px");
    fireEvent.keyDown(sep, { key: "Home" });
    expect(width()).toBe("224px");
  });

  it("dragging right by 80 px widens the column by 80 px; remembered on release", () => {
    render(<ChatSidebar />);
    const sep = screen.getByRole("separator");
    fireEvent.pointerDown(sep, { clientX: 264, pointerId: 1, button: 0 });
    fireEvent.pointerMove(sep, { clientX: 344, pointerId: 1 });
    expect(width()).toBe("380px");
    expect(mem[SIDEBAR_WIDTH_STORAGE_KEY]).toBeUndefined();
    fireEvent.pointerUp(sep, { clientX: 344, pointerId: 1 });
    expect(mem[SIDEBAR_WIDTH_STORAGE_KEY]).toBe("380");
  });

  it("a drag is clamped to min and max", () => {
    render(<ChatSidebar />);
    const sep = screen.getByRole("separator");
    fireEvent.pointerDown(sep, { clientX: 264, pointerId: 1, button: 0 });
    fireEvent.pointerMove(sep, { clientX: 2000, pointerId: 1 });
    expect(width()).toBe("400px");
    fireEvent.pointerMove(sep, { clientX: 0, pointerId: 1 });
    expect(width()).toBe("224px");
  });

  it("double-click goes back to the default and forgets the stored width", () => {
    mem[SIDEBAR_WIDTH_STORAGE_KEY] = "360";
    render(<ChatSidebar />);
    expect(width()).toBe("360px");
    fireEvent.doubleClick(screen.getByRole("separator"));
    expect(width()).toBe("300px");
    expect(mem[SIDEBAR_WIDTH_STORAGE_KEY]).toBeUndefined();
  });

  it("reads a remembered width back on the first render (no jump)", () => {
    mem[SIDEBAR_WIDTH_STORAGE_KEY] = "320";
    render(<ChatSidebar />);
    expect(width()).toBe("320px");
  });

  it("ignores a corrupted stored value and uses the default", () => {
    mem[SIDEBAR_WIDTH_STORAGE_KEY] = "wide please";
    render(<ChatSidebar />);
    expect(width()).toBe("300px");
  });

  it("caps a remembered width on a narrower desktop", () => {
    mem[SIDEBAR_WIDTH_STORAGE_KEY] = "400";
    window.innerWidth = 800;
    render(<ChatSidebar />);
    expect(width()).toBe("320px");
  });

  it("is desktop-only (the column itself is never on the phone)", () => {
    render(<ChatSidebar />);
    const sep = screen.getByRole("separator");
    expect(sep.className).toContain("hidden");
    expect(sep.className).toContain("md:block");
  });
});
