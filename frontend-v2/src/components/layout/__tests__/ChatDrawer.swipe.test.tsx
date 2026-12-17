/**
 * Swipe gestures of the chat drawer (operator report 15.12.2026: "a swipe
 * from the left in a chat opens the OLD navbar, it should open the chat
 * drawer"). One drawer, one way in: the edge swipe opens the drawer the
 * page's own sidebar icon opens — only where the page shows that icon — and a
 * swipe to the left closes it. Content that scrolls sideways keeps its swipe.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

vi.hoisted(() => {
  const mem: Record<string, string> = {};
  Object.defineProperty(globalThis, "localStorage", {
    value: {
      getItem: (k: string) => mem[k] ?? null,
      setItem: (k: string, v: string) => { mem[k] = v; },
      removeItem: (k: string) => { delete mem[k]; },
      clear: () => { for (const k of Object.keys(mem)) delete mem[k]; },
    },
    configurable: true,
    writable: true,
  });
});

const nav = vi.hoisted(() => ({ pathname: "/sessions" }));
const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => nav.pathname,
  useSearchParams: () => new URLSearchParams(),
}));

const pathOnly = (href: string | null) => (href ?? "").split("?")[0];
const iso = (dayOffset: number, h: number) => {
  const d = new Date();
  d.setDate(d.getDate() + dayOffset);
  d.setHours(h, 5, 0, 0);
  return d.toISOString();
};

const data = vi.hoisted(() => ({
  approvals: [] as unknown[],
  hostAgents: [] as unknown[],
  groups: [] as unknown[],
  // null = the record is off (404), like the live default
  recordChats: null as unknown[] | null,
  // last night's journey tests (GET /system/journeys); null = no run yet
  journeys: null as unknown,
}));
vi.mock("@/lib/api", () => ({
  clearToken: vi.fn(),
  api: {
    approvals: { list: vi.fn(async () => data.approvals) },
    boards: { list: vi.fn(async () => []) },
    system: { status: vi.fn(async () => null), journeys: vi.fn(async () => ({ result: data.journeys })) },
    tasks: { list: vi.fn(async () => []), comments: { list: vi.fn(async () => []) } },
    agents: {
      list: vi.fn(async () => []),
      listDockerSessions: vi.fn(async () => []),
      listHostSessions: vi.fn(async () => data.hostAgents),
    },
    groups: { list: vi.fn(async () => data.groups) },
    heads: { list: vi.fn(async () => ({ runs: [] })) },
    chatRecord: {
      listChats: vi.fn(async () => {
        if (data.recordChats === null) throw new Error('API 404: {"detail":{"reason":"chat_record_disabled"}}');
        return { chats: data.recordChats };
      }),
    },
  },
}));

const palette = vi.hoisted(() => ({ open: vi.fn() }));
// The journey count is admin-only; the journey test signs in as admin.
const user = vi.hoisted(() => ({ current: null as null | { id: string; role: string } }));
vi.mock("@/lib/store", () => {
  const state = {
    activeBoardId: "board-1",
    get currentUser() {
      return user.current;
    },
    sidebarCollapsed: false,
    toggleSidebar: () => {},
    setCommandPaletteOpen: palette.open,
  };
  return {
    useAppStore: Object.assign((sel?: (s: typeof state) => unknown) => (sel ? sel(state) : state), {
      setState: () => {},
    }),
  };
});

vi.mock("@/components/voice/live/NavVoiceButton", () => ({ NavVoiceButton: () => null }));
// Jarvis (the LiveKit voice assistant) — the drawer's round button starts it.
const voice = vi.hoisted(() => ({ toggleButton: vi.fn() }));
vi.mock("@/components/voice/VoiceWidget", () => ({ useVoiceContext: () => voice }));
vi.mock("@/components/shared/ThemeSwitch", () => ({ ThemeCycleButton: () => null }));

import MobileNav, { MobileNavProvider } from "../MobileNav";
import { ChatDrawer, DrawerButton } from "../ChatDrawer";
import { ChatSidebar } from "../ChatSidebar";
import { activeChatKey, setOpenChat } from "../useChatList";

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MobileNavProvider>{ui}</MobileNavProvider>
    </QueryClientProvider>,
  );
}

async function openDrawer() {
  wrap(
    <>
      <MobileNav />
      <ChatDrawer />
    </>,
  );
  await userEvent.click(screen.getByTestId("drawer-button"));
  return screen.getByTestId("chat-drawer");
}

beforeEach(() => {
  nav.pathname = "/sessions";
  localStorage.clear();
  data.approvals = [];
  data.groups = [];
  data.recordChats = null;
  data.hostAgents = [
    { id: "a1", name: "Recipe rework", status: "idle", last_task_activity_at: iso(0, 9), updated_at: iso(-30, 9) },
    { id: "a2", name: "Bench video", status: "working", last_task_activity_at: iso(0, 8), updated_at: iso(-30, 9) },
    { id: "a3", name: "Cooling stand", status: "idle", last_task_activity_at: iso(-4, 9), updated_at: iso(-30, 9) },
  ];
});

import { fireEvent } from "@testing-library/react";
import { useChatDrawerStore } from "@/lib/chatDrawerStore";
import { closeVerdict, EDGE_ZONE_PX, openVerdict, SWIPE_DISTANCE_PX } from "@/lib/drawerGesture";

let phone = true;
beforeEach(() => {
  phone = true;
  router.push.mockClear();
  useChatDrawerStore.getState().reset();
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: (query: string) => ({
      matches: phone && query.includes("max-width"),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    }),
  });
});

/** One finger from (x0,y0) to (x1,y1) in a few steps, on `target`. */
function swipe(target: Element, x0: number, y0: number, x1: number, y1 = y0) {
  const at = (x: number, y: number) => [{ clientX: x, clientY: y, identifier: 1, target }];
  fireEvent.touchStart(target, { touches: at(x0, y0), changedTouches: at(x0, y0) });
  for (let i = 1; i <= 4; i++) {
    const x = x0 + ((x1 - x0) * i) / 4;
    const y = y0 + ((y1 - y0) * i) / 4;
    fireEvent.touchMove(target, { touches: at(x, y), changedTouches: at(x, y) });
  }
  fireEvent.touchEnd(target, { touches: [], changedTouches: at(x1, y1) });
}

function shell(page: React.ReactNode = <MobileNav />) {
  return wrap(
    <>
      {page}
      <main data-testid="page">
        <p data-testid="message">A message</p>
        <div data-testid="code" style={{ overflowX: "auto" }}>
          <pre>long code line</pre>
        </div>
      </main>
      <ChatDrawer />
    </>,
  );
}

describe("drawer gesture decisions (lib/drawerGesture)", () => {
  it("opens on a sideways swipe to the right that starts in the edge strip", () => {
    expect(openVerdict({ x: 8, y: 400 }, { x: 8 + SWIPE_DISTANCE_PX, y: 410 })).toBe("open");
  });
  it("waits while the finger has not gone far enough", () => {
    expect(openVerdict({ x: 8, y: 400 }, { x: 30, y: 402 })).toBe("pending");
  });
  it("never opens from further in than the edge strip", () => {
    expect(openVerdict({ x: EDGE_ZONE_PX + 1, y: 400 }, { x: 300, y: 400 })).toBe("none");
  });
  it("a scroll up or down that drifts right stays a scroll", () => {
    expect(openVerdict({ x: 8, y: 400 }, { x: 14, y: 300 })).toBe("none");
    expect(openVerdict({ x: 8, y: 400 }, { x: 80, y: 340 })).toBe("none");
  });
  it("closes on a sideways swipe to the left, not on a scroll or a swipe to the right", () => {
    expect(closeVerdict({ x: 300, y: 400 }, { x: 300 - SWIPE_DISTANCE_PX, y: 405 })).toBe("close");
    expect(closeVerdict({ x: 300, y: 400 }, { x: 295, y: 250 })).toBe("none");
    expect(closeVerdict({ x: 100, y: 400 }, { x: 300, y: 400 })).toBe("pending");
  });
});

describe("edge swipe → the page's own drawer", () => {
  it("on a page with the sidebar icon, a swipe from the left edge opens the same drawer the icon opens", async () => {
    shell();
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
    swipe(screen.getByTestId("message"), 6, 400, 220);
    const drawer = await screen.findByTestId("chat-drawer");
    // The very drawer the icon controls — one drawer, no second menu.
    expect(drawer.id).toBe(screen.getByTestId("drawer-button").getAttribute("aria-controls"));
    expect(screen.getByTestId("drawer-button")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
  });

  it("the chat screen's own header icon (no app bar) works the same", async () => {
    // The chat header carries DrawerButton itself; the app bar is hidden there.
    shell(<header data-testid="chat-header"><DrawerButton /></header>);
    expect(screen.queryByTestId("mobile-app-bar")).toBeNull();
    swipe(screen.getByTestId("message"), 4, 300, 200);
    expect(await screen.findByTestId("chat-drawer")).toBeInTheDocument();
  });

  it("a screen without the sidebar icon (its own back link) leaves the swipe to the browser", () => {
    shell(<MobileNav showBar={false} />);
    swipe(screen.getByTestId("message"), 6, 400, 220);
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
  });

  it("a swipe that starts in the middle of the screen opens nothing", () => {
    shell();
    swipe(screen.getByTestId("message"), 120, 400, 330);
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
  });

  it("scrolling the chat up or down opens nothing", () => {
    shell();
    swipe(screen.getByTestId("message"), 6, 600, 30, 200);
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
  });

  it("a code block or table that scrolls sideways keeps its swipe", () => {
    shell();
    const code = screen.getByTestId("code");
    Object.defineProperty(code, "scrollWidth", { configurable: true, value: 900 });
    Object.defineProperty(code, "clientWidth", { configurable: true, value: 300 });
    swipe(code.querySelector("pre")!, 6, 400, 220);
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
  });

  it("on the desktop the swipe does nothing (the column is always there)", () => {
    phone = false;
    shell();
    swipe(screen.getByTestId("message"), 6, 400, 220);
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
  });
});

describe("swipe to close, and the drawer that stands in for the list", () => {
  it("a swipe to the left on the open drawer closes it", async () => {
    shell();
    await userEvent.click(screen.getByTestId("drawer-button"));
    const drawer = screen.getByTestId("chat-drawer");
    swipe(drawer, 300, 500, 60);
    await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
    expect(router.push).not.toHaveBeenCalled();
  });

  it("scrolling the chat list inside the drawer keeps it open", async () => {
    shell();
    await userEvent.click(screen.getByTestId("drawer-button"));
    swipe(screen.getByTestId("chat-drawer"), 200, 700, 190, 300);
    expect(screen.getByTestId("chat-drawer")).toBeInTheDocument();
  });

  it("opened by the browser's back (edge swipe in Safari): dismissing goes forward to the chat again", async () => {
    shell();
    act(() => useChatDrawerStore.getState().openForBack("/sessions?agent=a2"));
    expect(await screen.findByTestId("chat-drawer")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Close chats" }));
    await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
    expect(router.push).toHaveBeenCalledWith("/sessions?agent=a2", { scroll: false });
  });

  it("the same by swipe to the left and by Esc", async () => {
    shell();
    act(() => useChatDrawerStore.getState().openForBack("/sessions?agent=a2"));
    swipe(await screen.findByTestId("chat-drawer"), 300, 500, 60);
    await waitFor(() => expect(router.push).toHaveBeenCalledTimes(1));
    act(() => useChatDrawerStore.getState().openForBack("/sessions?agent=a3"));
    await screen.findByTestId("chat-drawer");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(router.push).toHaveBeenLastCalledWith("/sessions?agent=a3", { scroll: false }));
  });

  it("a pick in that drawer goes where it was picked — no extra step back to the old chat", async () => {
    shell();
    act(() => useChatDrawerStore.getState().openForBack("/sessions?agent=a2"));
    const drawer = await screen.findByTestId("chat-drawer");
    await userEvent.click(await within(drawer).findByText("Recipe rework"));
    await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
    expect(router.push).not.toHaveBeenCalled();
    expect(useChatDrawerStore.getState().returnTo).toBeNull();
  });

  it("leaving a page (shell unmounts) leaves the drawer closed for the next one", async () => {
    const first = shell();
    act(() => useChatDrawerStore.getState().openForBack("/sessions?agent=a2"));
    await screen.findByTestId("chat-drawer");
    first.unmount();
    expect(useChatDrawerStore.getState()).toMatchObject({ open: false, returnTo: null });
    shell();
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
  });
});

// Operator report 17.12.2026 (phone): "the side panel gets stuck half-way when
// you open it the second time; you can't create new chats". Every way in, a
// second and third time, must land fully open, and a "+" must leave it shut.
describe("open again, and again — always fully open, never half", () => {
  /** The panel has settled at x = 0: framer-motion leaves no translate
   *  behind (a half-open panel keeps e.g. translateX(-50%)). */
  const fullyOpen = async () => {
    const panel = await screen.findByTestId("chat-drawer");
    await waitFor(() => expect(panel.style.transform === "" || panel.style.transform === "none").toBe(true));
    expect(screen.getAllByTestId("chat-drawer-layer")).toHaveLength(1);
    expect(screen.getByTestId("drawer-button")).toHaveAttribute("aria-expanded", "true");
  };
  const closed = () => waitFor(() => expect(screen.queryByTestId("chat-drawer-layer")).toBeNull());

  it("icon → scrim → icon → scrim → icon: fully open each time", async () => {
    shell();
    for (let i = 0; i < 3; i++) {
      await userEvent.click(screen.getByTestId("drawer-button"));
      await fullyOpen();
      await userEvent.click(screen.getByRole("button", { name: "Close chats" }));
      await closed();
    }
    expect(router.push).not.toHaveBeenCalled();
  });

  it("edge swipe → swipe left → edge swipe → icon: fully open each time", async () => {
    shell();
    swipe(screen.getByTestId("message"), 6, 400, 220);
    await fullyOpen();
    swipe(screen.getByTestId("chat-drawer"), 300, 500, 60);
    await closed();
    swipe(screen.getByTestId("message"), 6, 400, 220);
    await fullyOpen();
    await userEvent.keyboard("{Escape}");
    await closed();
    await userEvent.click(screen.getByTestId("drawer-button"));
    await fullyOpen();
  });

  it("after back opened it and it was dismissed, the icon opens it fully again", async () => {
    shell();
    act(() => useChatDrawerStore.getState().openForBack("/sessions?agent=a2"));
    await fullyOpen();
    await userEvent.click(screen.getByRole("button", { name: "Close chats" }));
    await closed();
    await userEvent.click(screen.getByTestId("drawer-button"));
    await fullyOpen();
    expect(useChatDrawerStore.getState().returnTo).toBeNull();
  });

  it("'+ new chat' in the drawer closes it as a pick: it goes to the draft, never back to the old chat", async () => {
    shell();
    act(() => useChatDrawerStore.getState().openForBack("/sessions?agent=a2"));
    const drawer = await screen.findByTestId("chat-drawer");
    // The "+" moves onto the first section label once the chats are in.
    await waitFor(() => expect(within(drawer).getAllByTestId("chat-list-row")).toHaveLength(3));
    const plus = within(drawer).getByTestId("chat-list-plus");
    expect(plus).toHaveAttribute("href", "/sessions?new=1");
    await userEvent.click(plus);
    await closed();
    expect(router.push).not.toHaveBeenCalled();
    expect(useChatDrawerStore.getState()).toMatchObject({ open: false, returnTo: null });
  });
});

describe("a gesture the browser takes over settles — nothing half-done", () => {
  it("touchcancel mid-swipe (Safari took the edge for its own back) leaves the drawer shut; stray moves after it open nothing", () => {
    shell();
    const msg = screen.getByTestId("message");
    const at = (x: number, y: number) => [{ clientX: x, clientY: y, identifier: 1, target: msg }];
    fireEvent.touchStart(msg, { touches: at(6, 400), changedTouches: at(6, 400) });
    fireEvent.touchMove(msg, { touches: at(30, 401), changedTouches: at(30, 401) });
    fireEvent.touchCancel(msg, { touches: [], changedTouches: at(30, 401) });
    // A late move of the same finger must not finish the cancelled swipe.
    fireEvent.touchMove(msg, { touches: at(220, 402), changedTouches: at(220, 402) });
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
    expect(useChatDrawerStore.getState().open).toBe(false);
  });

  it("the next full swipe after a cancelled one opens the drawer fully", async () => {
    shell();
    const msg = screen.getByTestId("message");
    const at = (x: number, y: number) => [{ clientX: x, clientY: y, identifier: 1, target: msg }];
    fireEvent.touchStart(msg, { touches: at(6, 400), changedTouches: at(6, 400) });
    fireEvent.touchMove(msg, { touches: at(30, 401), changedTouches: at(30, 401) });
    fireEvent.touchCancel(msg, { touches: [], changedTouches: at(30, 401) });
    swipe(msg, 6, 400, 220);
    const panel = await screen.findByTestId("chat-drawer");
    await waitFor(() => expect(panel.style.transform === "" || panel.style.transform === "none").toBe(true));
  });

  it("a swipe-to-close the browser cancels leaves the drawer open (not half-closed)", async () => {
    shell();
    await userEvent.click(screen.getByTestId("drawer-button"));
    const drawer = screen.getByTestId("chat-drawer");
    const at = (x: number, y: number) => [{ clientX: x, clientY: y, identifier: 1, target: drawer }];
    fireEvent.touchStart(drawer, { touches: at(300, 500), changedTouches: at(300, 500) });
    fireEvent.touchMove(drawer, { touches: at(280, 500), changedTouches: at(280, 500) });
    fireEvent.touchCancel(drawer, { touches: [], changedTouches: at(280, 500) });
    fireEvent.touchMove(drawer, { touches: at(60, 500), changedTouches: at(60, 500) });
    expect(screen.getByTestId("chat-drawer")).toBeInTheDocument();
    expect(useChatDrawerStore.getState().open).toBe(true);
  });
});
