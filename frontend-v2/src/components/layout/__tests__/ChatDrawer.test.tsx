/**
 * The chat drawer (phone) and the chat column (desktop) — operator decision
 * 2026-11-18, variant C with variant A's menu.
 *
 * Pins: "New chat" on top, sections Waiting for you / Today / Earlier with a
 * calm row (title + time, one dot only for waiting/working), the drawer's
 * foot Models · Knowledge · Settings, a pick closes the drawer; the desktop
 * column carries Chat · Models · Knowledge + More at its foot.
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
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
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

// The user's own menu, where a test sets one; else the real hook.
const layout = vi.hoisted(() => ({ value: null as unknown }));
vi.mock("@/hooks/useNavLayout", async (real) => {
  const mod = await real<typeof import("@/hooks/useNavLayout")>();
  return { ...mod, useNavLayout: () => { const own = mod.useNavLayout(); return layout.value ? { ...own, layout: layout.value as ResolvedNavLayout } : own; } };
});

import MobileNav, { MobileNavProvider } from "../MobileNav";
import { ChatDrawer } from "../ChatDrawer";
import { ChatSidebar } from "../ChatSidebar";
import { ChatList } from "../ChatList";
import { activeChatKey, setOpenChat } from "../useChatList";
import { resolveLayout, type ResolvedNavLayout } from "@/lib/navLayout";

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MobileNavProvider>{ui}</MobileNavProvider>
    </QueryClientProvider>,
  );
}

async function openList() {
  wrap(<ChatList />);
  return screen.getByTestId("chat-list");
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
  layout.value = null;
  data.approvals = [];
  data.groups = [];
  data.recordChats = null;
  data.hostAgents = [
    { id: "a1", name: "Recipe rework", status: "idle", last_task_activity_at: iso(0, 9), updated_at: iso(-30, 9) },
    { id: "a2", name: "Bench video", status: "working", last_task_activity_at: iso(0, 8), updated_at: iso(-30, 9) },
    { id: "a3", name: "Cooling stand", status: "idle", last_task_activity_at: iso(-4, 9), updated_at: iso(-30, 9) },
  ];
});

describe("chat drawer (phone)", () => {
  it("is closed until the sidebar icon is tapped", () => {
    wrap(
      <>
        <MobileNav />
        <ChatDrawer />
      </>,
    );
    expect(screen.queryByTestId("chat-drawer")).toBeNull();
    expect(screen.getByTestId("drawer-button")).toHaveAttribute("aria-expanded", "false");
  });

  it("off the chat page nothing is marked, not even an open further chat", () => {
    expect(activeChatKey("/models", { kind: "agent", id: "a1" }, "c-2")).toBeNull();
    expect(activeChatKey("/sessions", { kind: "agent", id: "a1" }, "c-2")).toBe("chat:c-2");
    expect(activeChatKey("/sessions", { kind: "agent", id: "a1" }, null)).toBe("agent:a1");
    expect(activeChatKey("/sessions", undefined, null)).toBeNull();
    // the new chat view's page marks its chat the same way
    expect(activeChatKey("/chat", { kind: "agent", id: "a1" }, "c-2")).toBe("chat:c-2");
    expect(activeChatKey("/chat", { kind: "agent", id: "a1" }, null)).toBe("agent:a1");
    expect(activeChatKey("/chatter", { kind: "agent", id: "a1" }, null)).toBeNull();
  });

  it("closes when a menu row is picked", async () => {
    const drawer = await openDrawer();
    await userEvent.click(within(drawer).getByText("Models"));
    await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
  });

  it("is a dialog that holds its own navigation landmark", async () => {
    const drawer = await openDrawer();
    expect(drawer.tagName).toBe("DIV");
    expect(within(drawer).getByRole("navigation")).toHaveTextContent("Knowledge");
  });

  // Shell review A4: widening the window past md with the drawer open.
  it("closes when the window grows to the desktop layout", async () => {
    const listeners: (() => void)[] = [];
    let desktop = false;
    const original = window.matchMedia;
    window.matchMedia = ((q: string) => ({
      get matches() { return desktop; },
      media: q,
      addEventListener: (_: string, fn: () => void) => listeners.push(fn),
      removeEventListener: () => {},
    })) as unknown as typeof window.matchMedia;
    try {
      await openDrawer();
      desktop = true;
      act(() => listeners.forEach((fn) => fn()));
      await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
    } finally {
      window.matchMedia = original;
    }
  });

  // The phone menu as a sheet from the bottom (operator template 24.12.2026,
  // navigation/neu-handy-menu.png): the rarer pages and Settings on top, a
  // line, the main pages and Jarvis at the thumb. No chats in it.
  it("the template's order: Agents, Schedule, Skills, Files, Insights, Settings, More on top; the main pages below", async () => {
    const drawer = await openDrawer();
    const rare = within(within(drawer).getByTestId("nav-sheet-rare")).getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")]);
    const main = within(within(drawer).getByTestId("nav-sheet-main")).getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")]);
    expect(rare).toEqual([
      ["Agents", "/agents"],
      ["Schedule", "/schedule"],
      ["Skills", "/skills"],
      ["Files", "/files"],
      ["Insights", "/insights"],
      ["Settings", "/settings"],
      ["More", "/more"],
    ]);
    expect(main).toEqual([
      ["Chats", "/chats"],
      ["Models", "/runtimes"],
      ["Knowledge", "/knowledge"],
    ]);
    expect(within(drawer).getByTestId("nav-sheet-wordmark")).toHaveTextContent(/^Argyelan$/);
  });

  it("offers no \"Older chats\" while there are none, even where the user put it in the menu", async () => {
    layout.value = resolveLayout({ v: 1, main: ["chat", "older-chats", "models"], more: ["knowledge"], off: [] });
    const drawer = await openDrawer();
    const main = [...within(drawer).getByTestId("nav-sheet-main").querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(main).toEqual(["/chats", "/runtimes"]);
  });

  it("holds no chat list: the chats are their own page", async () => {
    const drawer = await openDrawer();
    expect(within(drawer).queryByTestId("chat-list")).toBeNull();
  });

  it("is a sheet from the bottom with a close button", async () => {
    const drawer = await openDrawer();
    expect(drawer.className).toContain("bottom-0");
    expect(drawer.className).not.toMatch(/\bleft-0\b/);
    await userEvent.click(within(drawer).getByRole("button", { name: "Close menu" }));
    await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
  });

  it("lights the row of the page that is open, and only that one", async () => {
    nav.pathname = "/runtimes";
    const drawer = await openDrawer();
    const lit = within(drawer).getAllByRole("link").filter((a) => a.getAttribute("aria-current") === "page");
    expect(lit.map((a) => a.textContent)).toEqual(["Models"]);
  });

  it("every row is a 48 px finger target", async () => {
    const drawer = await openDrawer();
    for (const a of within(drawer).getAllByRole("link")) expect(a.className).toMatch(/\bh-12\b/);
    expect(within(drawer).getByTestId("drawer-jarvis").className).toMatch(/\bh-12\b/);
  });

  it("'Talk to Jarvis' starts Jarvis and closes the sheet", async () => {
    voice.toggleButton.mockClear();
    const drawer = await openDrawer();
    await userEvent.click(within(drawer).getByRole("button", { name: "Talk to Jarvis" }));
    expect(voice.toggleButton).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
  });

  it("moves focus into the sheet and gives it back to the menu button on close", async () => {
    await openDrawer();
    expect(document.activeElement).toBe(screen.getByTestId("chat-drawer"));
    await userEvent.tab();
    expect(document.activeElement).toBe(screen.getByTestId("nav-sheet-close"));
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("chat-drawer")).toBeNull());
    expect(document.activeElement).toBe(screen.getByTestId("drawer-button"));
  });

  it("Tab from the last control wraps to the first, never into the page behind", async () => {
    const drawer = await openDrawer();
    within(drawer).getByTestId("drawer-jarvis").focus();
    await userEvent.tab();
    expect(document.activeElement).toBe(within(drawer).getByTestId("nav-sheet-close"));
    await userEvent.tab({ shift: true });
    expect(document.activeElement).toBe(within(drawer).getByTestId("drawer-jarvis"));
  });
});

describe("chat list (the /chats page and the desktop column)", () => {
  it("shows two chats of the same agent once the record has a further chat (chats slice S2)", async () => {
    data.recordChats = [
      { id: "d-1", title: "Recipe rework", legacyAgentId: "a1", agentDefault: true, archived: false, lastActivityAt: iso(0, 9) },
      { id: "c-2", title: "Recipe rework", harness: "omp", legacyAgentId: "a1", agentDefault: false, archived: false, lastActivityAt: iso(0, 10), createdAt: iso(0, 9) },
    ];
    const drawer = await openList();
    const today = () => within(drawer).getByTestId("chat-section-today");
    await waitFor(() => expect(within(today()).getAllByTestId("chat-list-row")).toHaveLength(3));
    const rows = within(today()).getAllByTestId("chat-list-row");
    expect(rows.map((r) => r.querySelector(".truncate")?.textContent)).toEqual([
      "Recipe rework · chat 2", "Recipe rework", "Bench video",
    ]);
    expect(rows[0]).toHaveAttribute("href", "/sessions?agent=a1&enter=1&chat=c-2");
    expect(rows[1]).toHaveAttribute("href", "/sessions?agent=a1&enter=1");
  });

  it("marks the open further chat — not the agent row it shares an agent with", async () => {
    data.recordChats = [
      { id: "d-1", title: "Recipe rework", legacyAgentId: "a1", agentDefault: true, archived: false, lastActivityAt: iso(0, 9) },
      { id: "c-2", title: "Recipe rework", harness: "omp", legacyAgentId: "a1", agentDefault: false, archived: false, lastActivityAt: iso(0, 10), createdAt: iso(0, 9) },
    ];
    // The sessions page remembers the agent; ChatView names the open chat.
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "a1" }]));
    act(() => setOpenChat("c-2"));
    try {
      const drawer = await openList();
      await waitFor(() => expect(within(drawer).getAllByTestId("chat-list-row")).toHaveLength(4));
      const row = (key: string) => within(drawer).getAllByTestId("chat-list-row").find((r) => r.getAttribute("data-chat") === key)!;
      expect(row("chat:c-2")).toHaveAttribute("aria-current", "page");
      expect(row("agent:a1")).not.toHaveAttribute("aria-current");
      // Back in the agent's own chat: the agent row again.
      act(() => setOpenChat(null));
      expect(row("agent:a1")).toHaveAttribute("aria-current", "page");
      expect(row("chat:c-2")).not.toHaveAttribute("aria-current");
    } finally {
      act(() => setOpenChat(null));
    }
  });

  it("with the record off the list is the agents' list", async () => {
    const drawer = await openList();
    await waitFor(() => expect(within(drawer).getByTestId("chat-section-today")).toBeInTheDocument());
    expect(within(drawer).getAllByTestId("chat-list-row").map((r) => r.getAttribute("data-chat")))
      .toEqual(["agent:a1", "agent:a2", "agent:a3"]);
  });

  it("sorts chats into Waiting for you, Today and Earlier", async () => {
    data.approvals = [{ id: "p1", agent_id: "a3", status: "pending" }];
    const drawer = await openList();
    await waitFor(() => expect(within(drawer).getByTestId("chat-section-waiting")).toBeInTheDocument());
    const titles = (id: string) =>
      within(within(drawer).getByTestId(id)).getAllByTestId("chat-list-row").map((r) => r.querySelector(".truncate")?.textContent);
    expect(titles("chat-section-waiting")).toEqual(["Cooling stand"]);
    expect(titles("chat-section-today")).toEqual(["Recipe rework", "Bench video"]);
    expect(within(drawer).queryByTestId("chat-section-earlier")).toBeNull();
    expect(within(drawer).getByRole("heading", { name: /^Needs you/ })).toBeInTheDocument();
  });

  // Operator pictures 18.11.2026: the desktop had a Today section the phone
  // did not — opening a chat on one device must not regroup it there.
  it("opening an old chat on this device does not move it to Today", async () => {
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "a3" }]));
    const drawer = await openList();
    await waitFor(() => expect(within(drawer).getByTestId("chat-section-earlier")).toBeInTheDocument());
    expect(within(within(drawer).getByTestId("chat-section-earlier")).getByText("Cooling stand")).toBeInTheDocument();
  });

  it("an older chat lands in Earlier", async () => {
    const drawer = await openList();
    await waitFor(() => expect(within(drawer).getByTestId("chat-section-earlier")).toBeInTheDocument());
    expect(within(within(drawer).getByTestId("chat-section-earlier")).getByText("Cooling stand")).toBeInTheDocument();
  });

  it("a row is title + time with one dot only for working or waiting — no badges", async () => {
    const drawer = await openList();
    await waitFor(() => expect(within(drawer).getAllByTestId("chat-list-row")).toHaveLength(3));
    const row = (name: string) => within(drawer).getByText(name).closest("a") as HTMLElement;
    expect(row("Bench video").querySelector("[data-state='working']")).not.toBeNull();
    expect(row("Recipe rework").querySelector("[data-state]")).toBeNull();
    expect(row("Recipe rework")).toHaveAttribute("href", "/sessions?agent=a1&enter=1");
    expect(row("Recipe rework").textContent).toMatch(/Recipe rework\d{2}:05/);
  });

  it("marks the chat that is open on the chat page", async () => {
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "a2" }]));
    const drawer = await openList();
    await waitFor(() => expect(within(drawer).getAllByTestId("chat-list-row")).toHaveLength(3));
    expect(within(drawer).getByText("Bench video").closest("a")).toHaveAttribute("aria-current", "page");
    expect(within(drawer).getByText("Recipe rework").closest("a")).not.toHaveAttribute("aria-current");
  });

  it("says so when there are no chats", async () => {
    data.hostAgents = [];
    const list = await openList();
    await waitFor(() => expect(within(list).getByText("No chats yet")).toBeInTheDocument());
  });

  it("puts the number of waiting chats beside 'Waiting for you', in sentence case", async () => {
    data.approvals = [{ id: "p1", agent_id: "a3", status: "pending" }];
    const list = await openList();
    const waiting = await within(list).findByTestId("chat-section-waiting");
    expect(within(waiting).getByTestId("chat-section-count")).toHaveTextContent("1");
    expect(within(waiting).getByRole("heading").className).not.toContain("label-sys");
  });
});

describe("chat column (desktop)", () => {
  it("shows the list and Models · Knowledge · More above it — no Chat row, the chats are right there", async () => {
    wrap(<ChatSidebar />);
    const column = screen.getByTestId("chat-sidebar");
    await waitFor(() => expect(within(column).getAllByTestId("chat-list-row")).toHaveLength(3));
    const nav = within(column).getByRole("navigation", { name: "Main navigation" });
    expect(within(nav).getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Models", "/runtimes"],
      ["Knowledge", "/knowledge"],
      ["More", "/more"],
    ]);
  });

  // Head runs with their archive, groups and the group archive are not rows
  // of this list. A quiet "All chats" link under it led to the full list
  // (critic 28.11.); the operator found it not useful (29.11.2026), so it
  // left the column — the full list stays one search away (CommandPalette).
  it("has no 'All chats' link in the column any more", async () => {
    wrap(<ChatSidebar />);
    const column = screen.getByTestId("chat-sidebar");
    await waitFor(() => expect(within(column).getAllByTestId("chat-list-row")).toHaveLength(3));
    expect(within(column).queryByTestId("chat-list-all")).toBeNull();
    expect(within(column).queryByText("All chats")).toBeNull();
  });

  // Wordmark without the domain ending (operator 29.11.2026): "argyelan.ai"
  // reads "argyelan"; a two-part name like "Mission.Control"
  // keeps both parts.
  it("the wordmark drops a domain ending but keeps a two-part name", async () => {
    const { wordmarkParts } = await import("@/lib/brand");
    expect(wordmarkParts("argyelan.ai")).toEqual({ main: "argyelan", accent: "" });
    expect(wordmarkParts("example.com")).toEqual({ main: "example", accent: "" });
    expect(wordmarkParts("Mission.Control")).toEqual({ main: "Mission", accent: ".Control" });
    expect(wordmarkParts("Solo")).toEqual({ main: "Solo", accent: "" });
  });

  it("puts New chat, search and Chat · Models · Knowledge · More ABOVE the chat list; the account row stays at the bottom", () => {
    wrap(<ChatSidebar />);
    const column = screen.getByTestId("chat-sidebar");
    const newChat = within(column).getByTestId("chat-list-new");
    const search = within(column).getByTestId("chat-sidebar-search");
    const menu = within(column).getByRole("navigation", { name: "Main navigation" });
    const list = within(column).getByTestId("chat-list");
    const scroll = within(column).getByTestId("chat-sidebar-scroll");
    const follows = (a: Element, b: Element) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    expect(follows(newChat, search)).toBe(true);
    expect(follows(search, menu)).toBe(true);
    expect(follows(menu, list)).toBe(true);
    expect(scroll).toContainElement(list);
    expect(scroll).not.toContainElement(menu);
    expect(scroll).not.toContainElement(newChat);
    // the column's last child is the account row, after the list
    expect(follows(scroll, column.lastElementChild!)).toBe(true);
  });

  it("lights More on the More page (aria-current), and nothing else", async () => {
    nav.pathname = "/more";
    wrap(<ChatSidebar />);
    const column = screen.getByTestId("chat-sidebar");
    const menu = within(column).getByRole("navigation", { name: "Main navigation" });
    expect(within(menu).getByRole("link", { name: "More" })).toHaveAttribute("aria-current", "page");
    for (const name of ["Models", "Knowledge"]) {
      expect(within(menu).getByRole("link", { name })).not.toHaveAttribute("aria-current");
    }
  });

  it("More is not lit on a tab's page", () => {
    nav.pathname = "/runtimes";
    wrap(<ChatSidebar />);
    const menu = within(screen.getByTestId("chat-sidebar")).getByRole("navigation", { name: "Main navigation" });
    expect(within(menu).getByRole("link", { name: "More" })).not.toHaveAttribute("aria-current");
  });

  it("adds failed journey tests to the inbox's number — on More, where Inbox is, not on Chats (admin)", async () => {
    user.current = { id: "u1", role: "admin" };
    data.approvals = [{ id: "p1", agent_id: "a3", status: "pending" }];
    data.journeys = {
      status: "red", finished_at: new Date().toISOString(), commit: "abc", total: 3, passed: 1,
      failed: ["J-usage", "J-setup"], known_gaps: 0, reason: null,
    };
    await openDrawer();
    await waitFor(() =>
      expect(screen.getByTestId("chat-drawer").querySelector('a[data-tab="more"] [data-testid="main-nav-badge"]')).toHaveTextContent("3"),
    );
    data.journeys = null;
    user.current = null;
  });

  it("carries the waiting count beside 'Waiting for you' in the column", async () => {
    data.approvals = [{ id: "p1", agent_id: "a3", status: "pending" }];
    wrap(<ChatSidebar />);
    await waitFor(() => expect(screen.getByTestId("chat-section-count")).toHaveTextContent("1"));
  });

  // Operator pictures 18.11.2026: search (⌘K) was missing in the column.
  it("offers search (⌘K) and opens the command palette", async () => {
    wrap(<ChatSidebar />);
    const search = screen.getByTestId("chat-sidebar-search");
    expect(search).toHaveTextContent("⌘K");
    await userEvent.click(search);
    expect(palette.open).toHaveBeenCalledWith(true);
  });

  // …and the last row was cut by the nav block without a fade.
  it("fades the list out above the nav block instead of cutting a row", () => {
    wrap(<ChatSidebar />);
    expect(screen.getByTestId("chat-sidebar-scroll").className).toContain("fade-bottom");
    // …and the class is real: a bottom mask plus as much end padding.
    const css = readFileSync(resolve(__dirname, "../../../styles/globals.css"), "utf8");
    expect(css).toMatch(/\.fade-bottom\s*\{[^}]*mask-image:\s*linear-gradient\(to bottom[^}]*padding-bottom:\s*32px/);
  });

  it("has no collapse button (the column cannot collapse)", () => {
    wrap(<ChatSidebar />);
    expect(screen.queryByRole("button", { name: /collapse/i })).toBeNull();
  });
});
