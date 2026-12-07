import React from "react";
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import en from "../../../../messages/en.json";

// The search box (concept "New chat and search", P5): empty = recent chats,
// typing = Chats → In messages → Commands → Pages; an agent opens its chat.
//
// History kept: the palette used to carry "Approve all approvals" — one
// Enter resolved every open approval with no confirmation and no undo — and
// advertised shortcuts (Cmd+N, Cmd+Shift+A) that no handler implements.

const nav = vi.hoisted(() => ({ push: vi.fn() }));
// The user's layout (Settings › Navigation) — the palette must ignore it.
const layoutState = vi.hoisted(() => ({ stored: undefined as unknown }));
vi.mock("@/hooks/useNavLayout", async () => {
  const { resolveLayout } = await import("@/lib/navLayout");
  return {
    useNavLayout: () => ({ stored: layoutState.stored, layout: resolveLayout(layoutState.stored), save: () => {} }),
  };
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: nav.push, replace: vi.fn() }),
  usePathname: () => "/",
}));

vi.mock("framer-motion", () => ({
  motion: new Proxy(
    {},
    {
      get:
        (_t, tag: string) =>
        ({ children, initial: _i, animate: _a, exit: _e, transition: _tr, ...rest }: Record<string, unknown>) =>
          React.createElement(tag, rest, children as React.ReactNode),
    }
  ),
  AnimatePresence: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
  useReducedMotion: () => true,
}));

const state = vi.hoisted(() => ({
  commandPaletteOpen: true,
  activeBoardId: null,
  setCommandPaletteOpen: vi.fn(),
}));
vi.mock("@/lib/store", () => ({
  useAppStore: (selector?: (s: typeof state) => unknown) => (selector ? selector(state) : state),
}));

type Hit = { chatId: string; agentId: string | null; snippet: string; highlight: [number, number] };
const rec = vi.hoisted(() => ({
  chats: [] as unknown[],
  search: { hits: [] as Hit[], enabled: true } as unknown,
  searchError: null as Error | null,
}));
const apiMock = vi.hoisted(() => ({
  agents: { list: vi.fn(async () => []) },
  approvals: { list: vi.fn(async () => []), resolve: vi.fn() },
  chatRecord: {
    listChats: vi.fn(async () => ({ chats: rec.chats })),
    search: vi.fn(async (_q: string) => {
      if (rec.searchError) throw rec.searchError;
      return rec.search;
    }),
  },
}));
vi.mock("@/lib/api", () => ({ api: apiMock }));

// The chat list's own data (drawer + desktop column) — the palette reads it.
const list = vi.hoisted(() => ({
  waiting: [] as unknown[],
  today: [] as unknown[],
  earlier: [] as unknown[],
}));
vi.mock("@/components/layout/useChatList", () => ({
  useChatList: () => ({ ...list, waitingCount: 0, loaded: true }),
}));

// Voice PR 5: Jarvis is reachable from the palette while the sidebar mic is
// the lead agent's live voice. Default: no lead → no Jarvis item.
const live = vi.hoisted(() => ({ lead: null as null | { agentId: string; agentName: string } }));
vi.mock("@/components/voice/live/VoiceLiveCall", () => ({
  useVoiceLiveCall: () => (live.lead ? { lead: live.lead } : null),
}));
const jarvis = vi.hoisted(() => ({ toggleButton: vi.fn() }));
vi.mock("@/components/voice/VoiceWidget", () => ({ useVoiceContext: () => jarvis }));

import CommandPalette from "../CommandPalette";
import { NEW_CHAT_HREF } from "@/components/layout/ChatList";
import { paletteCommands } from "@/extensionPoints/paletteCommands";
import { navPages } from "@/extensionPoints/navPages";
import { Rocket } from "lucide-react";

const row = (key: string, title: string, at: string, extra: Record<string, unknown> = {}) => {
  const [kind, id] = key.split(":");
  return {
    key,
    kind: kind === "group" ? "group" : "agent",
    id,
    title,
    at,
    state: "idle",
    href: kind === "group" ? `/sessions?group=${id}&from=link` : `/sessions?agent=${id}&from=link`,
    ...extra,
  };
};

beforeAll(() => {
  // cmdk measures its list; jsdom has no ResizeObserver / scrollIntoView.
  if (!("ResizeObserver" in globalThis)) {
    (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? function () {};
});

beforeEach(() => {
  nav.push.mockClear();
  state.setCommandPaletteOpen.mockClear();
  apiMock.chatRecord.search.mockClear();
  rec.chats = [];
  rec.search = { hits: [], enabled: true };
  rec.searchError = null;
  list.waiting = [];
  list.today = [
    row("agent:a1", "Alpha", "2026-11-28T10:00:00Z"),
    row("chat:c2", "Cooling stand", "2026-11-28T09:00:00Z", { id: "a1", chatId: "c2", href: "/sessions?agent=a1&from=link&chat=c2" }),
  ];
  list.earlier = [
    row("agent:a2", "Beta", "2026-11-20T10:00:00Z"),
    row("group:g1", "Release crew", "2026-11-19T10:00:00Z"),
  ];
});

afterEach(() => {
  vi.useRealTimers();
});

function renderPalette(qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(
    <QueryClientProvider client={qc}>
      <CommandPalette />
    </QueryClientProvider>
  );
}

const input = () => screen.getByRole("combobox");
const group = (testId: string) => screen.queryByTestId(testId);

describe("CommandPalette — empty box = recent chats", () => {
  it("shows the recent chats, no pages", () => {
    renderPalette();
    const recent = group("palette-group-recent")!;
    expect(recent).toBeInTheDocument();
    expect(within(recent).getAllByTestId("palette-chat").map((el) => el.textContent)).toEqual(
      expect.arrayContaining([expect.stringContaining("Alpha"), expect.stringContaining("Beta")]),
    );
    expect(group("palette-group-pages")).toBeNull();
    // the settings gear appears only while searching — not on every recent row
    expect(screen.queryByTestId("palette-agent-settings")).toBeNull();
  });

  it("puts a pinned chat first", async () => {
    rec.chats = [{ id: "d2", agentDefault: true, legacyAgentId: "a2", pinned: true }];
    renderPalette();
    await waitFor(() => {
      const first = within(group("palette-group-recent")!).getAllByTestId("palette-chat")[0];
      expect(first).toHaveTextContent("Beta");
    });
  });
});

describe("CommandPalette — typing: groups and ranking", () => {
  it("'Chats' finds by title, an agent hit opens its chat — not its settings page", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "alph" } });
    const chats = group("palette-group-chats")!;
    const items = within(chats).getAllByTestId("palette-chat");
    expect(items[0]).toHaveTextContent("Alpha");
    fireEvent.click(items[0]);
    expect(nav.push).toHaveBeenCalledWith("/sessions?agent=a1&from=link");
    expect(nav.push).not.toHaveBeenCalledWith("/agents/a1");
  });

  it("a titled further chat is found by its agent's name, below the agent's own chat", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "alph" } });
    const items = within(group("palette-group-chats")!).getAllByTestId("palette-chat");
    expect(items.map((el) => el.getAttribute("data-key"))).toEqual(["agent:a1", "chat:c2"]);
  });

  it("the agent's settings are a second action on its row", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "beta" } });
    fireEvent.click(screen.getByRole("button", { name: en.shell.searchAgentSettings.replace("{name}", "Beta") }));
    expect(nav.push).toHaveBeenCalledWith("/agents/a2");
  });

  it("while searching every chat row keeps the gear's slot, so the times line up", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "a" } });
    const items = within(group("palette-group-chats")!).getAllByTestId("palette-chat");
    expect(items.length).toBeGreaterThan(1);
    for (const item of items) {
      const last = item.lastElementChild!;
      const testId = last.getAttribute("data-testid");
      expect(["palette-agent-settings", "palette-gear-slot"]).toContain(testId);
    }
    expect(items.some((i) => i.querySelector('[data-testid="palette-gear-slot"]'))).toBe(true);
  });

  it("groups stand in the order Chats → Commands → Pages", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "se" } });
    const order = screen.getAllByTestId(/^palette-group-/).map((el) => el.getAttribute("data-testid"));
    expect(order.indexOf("palette-group-pages")).toBe(order.length - 1);
  });

  it("'Commands' holds New chat, which opens the draft", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "new" } });
    fireEvent.click(within(group("palette-group-commands")!).getByText(en.cockpit.newChat));
    expect(nav.push).toHaveBeenCalledWith("/sessions?new=1");
    // one link for both doors (list button + palette) — they cannot drift
    expect(nav.push).toHaveBeenCalledWith(NEW_CHAT_HREF);
  });

  // The column's "All chats" link is gone (29.11.2026); head runs, groups and
  // their archives stay reachable on the desktop through the search.
  it("'Commands' holds All chats, which opens the full list", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "all chats" } });
    fireEvent.click(within(group("palette-group-commands")!).getByText(en.cockpit.allChats));
    expect(nav.push).toHaveBeenCalledWith("/sessions?all=1");
  });

  it("finds All chats by 'archive' too", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "archive" } });
    expect(within(group("palette-group-commands")!).getByText(en.cockpit.allChats)).toBeInTheDocument();
  });

  it("no fake 'New task' command that only opens a page", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "new" } });
    expect(screen.queryByText(en.shell.newTask)).toBeNull();
  });

  it("nothing matches → 'No results'", async () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "zz" } });
    expect(await screen.findByText(en.shell.noResults)).toBeInTheDocument();
  });
});

describe("CommandPalette — 'In messages' (server search)", () => {
  it("asks only from three characters and after the 250 ms pause", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    renderPalette();
    fireEvent.change(input(), { target: { value: "kü" } }); // lang-de-ok: umlaut search term
    await act(async () => { vi.advanceTimersByTime(400); });
    expect(apiMock.chatRecord.search).not.toHaveBeenCalled();
    fireEvent.change(input(), { target: { value: "küh" } }); // lang-de-ok: umlaut search term
    fireEvent.change(input(), { target: { value: "kühl" } }); // lang-de-ok: umlaut search term
    await act(async () => { vi.advanceTimersByTime(240); });
    expect(apiMock.chatRecord.search).not.toHaveBeenCalled();
    await act(async () => { vi.advanceTimersByTime(20); });
    expect(apiMock.chatRecord.search).toHaveBeenCalledTimes(1);
    expect(apiMock.chatRecord.search.mock.calls[0][0]).toBe("kühl"); // lang-de-ok: umlaut search term
  });

  it("shows one hit per chat with the word highlighted; a tap opens the chat", async () => {
    rec.chats = [{ id: "c2", agentDefault: false, legacyAgentId: "a1", pinned: false }];
    rec.search = {
      enabled: true,
      hits: [{ chatId: "c2", agentId: "a1", snippet: "…print the Kühlstand base", highlight: [11, 20] }], // lang-de-ok: umlaut search term
    };
    renderPalette();
    fireEvent.change(input(), { target: { value: "kühl" } }); // lang-de-ok: umlaut search term
    const hit = await screen.findByTestId("palette-message-hit");
    expect(within(group("palette-group-messages")!).getAllByTestId("palette-message-hit")).toHaveLength(1);
    expect(hit.querySelector("mark")).toHaveTextContent("Kühlstand"); // lang-de-ok: umlaut search term
    expect(hit).toHaveTextContent("Cooling stand");
    fireEvent.click(hit);
    expect(nav.push).toHaveBeenCalledWith("/sessions?agent=a1&from=link&chat=c2");
  });

  it("a tap on a message hit carries the message (and its session) into the chat link", async () => {
    rec.chats = [{ id: "c1", agentDefault: true, legacyAgentId: "a1", pinned: false }];
    rec.search = {
      enabled: true,
      hits: [{ chatId: "c1", agentId: "a1", eventId: "ev-9", sessionId: "s-old", snippet: "the Kühlstand", highlight: [4, 13] }], // lang-de-ok: umlaut search term
    };
    renderPalette();
    fireEvent.change(input(), { target: { value: "kühl" } }); // lang-de-ok: umlaut search term
    fireEvent.click(await screen.findByTestId("palette-message-hit"));
    expect(nav.push).toHaveBeenCalledWith("/sessions?agent=a1&from=link&msg=ev-9&msgChat=c1&msgSession=s-old");
  });

  it("record off (enabled: false) → the group stays hidden, quietly", async () => {
    rec.search = { hits: [], enabled: false };
    renderPalette();
    fireEvent.change(input(), { target: { value: "alpha" } });
    await waitFor(() => expect(apiMock.chatRecord.search).toHaveBeenCalled());
    // the answer may still be on its way: wait for it, never for one tick
    await waitFor(() => expect(group("palette-group-messages")).toBeNull());
    expect(screen.queryByText(en.shell.searchSearching)).toBeNull();
    expect(group("palette-group-chats")).toBeInTheDocument();
  });

  it("'off' outlives the box: the next open asks no more and flashes no 'Searching…'", async () => {
    rec.search = { hits: [], enabled: false };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = renderPalette(qc);
    fireEvent.change(input(), { target: { value: "alpha" } });
    await waitFor(() => expect(apiMock.chatRecord.search).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(group("palette-group-messages")).toBeNull());
    view.unmount();
    renderPalette(qc);
    fireEvent.change(input(), { target: { value: "beta" } });
    expect(screen.queryByText(en.shell.searchSearching)).toBeNull();
    await new Promise((r) => setTimeout(r, 400));
    expect(screen.queryByText(en.shell.searchSearching)).toBeNull();
    expect(apiMock.chatRecord.search).toHaveBeenCalledTimes(1);
  });

  it("a server error (500) shows nothing for that query but does not switch the search off", async () => {
    rec.searchError = new Error("API 500: boom");
    renderPalette();
    fireEvent.change(input(), { target: { value: "alpha" } });
    await waitFor(() => expect(apiMock.chatRecord.search).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(group("palette-group-messages")).toBeNull());
    rec.searchError = null;
    rec.search = { enabled: true, hits: [{ chatId: "c2", agentId: "a1", snippet: "beta notes", highlight: [0, 4] }] };
    rec.chats = [{ id: "c2", agentDefault: false, legacyAgentId: "a1", pinned: false }];
    fireEvent.change(input(), { target: { value: "beta" } });
    await waitFor(() => expect(apiMock.chatRecord.search).toHaveBeenCalledTimes(2));
    expect(await screen.findByTestId("palette-message-hit")).toBeInTheDocument();
  });

  it("once the record says it is off, typing on asks the server no more", async () => {
    rec.search = { hits: [], enabled: false };
    renderPalette();
    fireEvent.change(input(), { target: { value: "alpha" } });
    await waitFor(() => expect(apiMock.chatRecord.search).toHaveBeenCalledTimes(1));
    fireEvent.change(input(), { target: { value: "alpha chat" } });
    await new Promise((r) => setTimeout(r, 400));
    expect(apiMock.chatRecord.search).toHaveBeenCalledTimes(1);
  });

  it("an older backend (404) → the group stays hidden, the rest works", async () => {
    rec.searchError = new Error('API 404: {"detail":"Not Found"}');
    renderPalette();
    fireEvent.change(input(), { target: { value: "alpha" } });
    await waitFor(() => expect(apiMock.chatRecord.search).toHaveBeenCalled());
    await waitFor(() => expect(group("palette-group-messages")).toBeNull());
    expect(screen.queryByText(en.shell.searchSearching)).toBeNull();
    expect(group("palette-group-chats")).toBeInTheDocument();
  });
});

describe("CommandPalette — no one-keystroke bulk approval", () => {
  it("offers no 'Approve all approvals' action", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "approv" } });
    expect(screen.queryByText("Approve all approvals")).not.toBeInTheDocument();
  });

  it("the inbox is a page that only navigates", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "inbox" } });
    fireEvent.click(within(group("palette-group-pages")!).getByText("Inbox"));
    expect(nav.push).toHaveBeenCalledWith("/inbox");
    expect(apiMock.approvals.resolve).not.toHaveBeenCalled();
  });

  it("does not advertise shortcuts that no handler implements", () => {
    renderPalette();
    expect(screen.queryByText("Cmd+N")).not.toBeInTheDocument();
    expect(screen.queryByText("Cmd+Shift+A")).not.toBeInTheDocument();
  });
});

describe("CommandPalette — Jarvis (classic voice), voice PR 5", () => {
  it("offers Jarvis while the sidebar mic is the lead's live voice; selecting it starts Jarvis and closes", () => {
    live.lead = { agentId: "lead-1", agentName: "Chief" };
    try {
      renderPalette();
      const item = screen.getByTestId("palette-jarvis");
      expect(item).toHaveTextContent(en.voiceLive.jarvisClassic);
      item.click();
      expect(jarvis.toggleButton).toHaveBeenCalledTimes(1);
      expect(state.setCommandPaletteOpen).toHaveBeenCalledWith(false);
    } finally {
      live.lead = null;
    }
  });

  it("no Jarvis item when the live voice is off — the sidebar mic is Jarvis then", () => {
    renderPalette();
    expect(screen.queryByTestId("palette-jarvis")).toBeNull();
  });
});

// ADR-107: commands and pages come from the `palette.command` and `nav.page`
// registries — a registered entry shows up without touching the palette.
// Sabotage probe: build `commands` or `pages` from a fixed list again → red.
describe("CommandPalette — read from the registries", () => {
  it("a registered command is listed and runs with navigate + close", () => {
    const run = vi.fn(({ navigate }: { navigate: (h: string) => void }) => navigate("/test-target"));
    const off = paletteCommands.register({
      id: "test-launch",
      buildingBlock: "core",
      label: { key: "test.launch", fallback: "Launch the probe" },
      icon: Rocket,
      keywords: ["rakete"],
      run,
    });
    try {
      renderPalette();
      const commands = group("palette-group-commands")!;
      expect(within(commands).getByText("Launch the probe")).toBeInTheDocument();
      fireEvent.change(input(), { target: { value: "rakete" } });
      fireEvent.click(within(group("palette-group-commands")!).getByText("Launch the probe"));
      expect(run).toHaveBeenCalledTimes(1);
      expect(nav.push).toHaveBeenCalledWith("/test-target");
      expect(state.setCommandPaletteOpen).toHaveBeenCalledWith(false);
    } finally {
      off();
    }
  });

  it("a registered page is found while typing, by its label and its keywords", () => {
    const off = navPages.register({
      id: "test-devices",
      buildingBlock: "core",
      label: { key: "test.devices", fallback: "Device status" },
      icon: Rocket,
      href: "/test-devices",
      defaultPlacement: "more",
      keywords: ["fans"],
    });
    try {
      renderPalette();
      fireEvent.change(input(), { target: { value: "fans" } });
      fireEvent.click(within(group("palette-group-pages")!).getByText("Device status"));
      expect(nav.push).toHaveBeenCalledWith("/test-devices");
    } finally {
      off();
    }
  });

  // D18 (operator decision 04.12.2026): one name per page on every menu
  // surface — the menu name. The old words stay searchable.
  // Sabotage probe: show `label(p.label)` again → "Runtimes" instead of "Models", red.
  it("shows a page by its menu name; the old words still find it ('runtimes' → Models, 'sessions' → Chat)", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "runtimes" } });
    const pages = group("palette-group-pages")!;
    expect(within(pages).getByText("Models")).toBeInTheDocument();
    expect(within(pages).queryByText("Runtimes")).toBeNull();
    fireEvent.change(input(), { target: { value: "sessions" } });
    expect(within(group("palette-group-pages")!).getByText("Chat")).toBeInTheDocument();
  });

  // ADR-107 §5 / D10: search is the way back to a hidden page. The palette
  // must never filter by the user's layout. Sabotage probe: filter `pages`
  // by `useNavLayout().layout.off` → red.
  it("finds a page the user placed 'off'", () => {
    layoutState.stored = { v: 1, main: [], more: [], off: ["insights"] };
    try {
      renderPalette();
      fireEvent.change(input(), { target: { value: "insights" } });
      expect(within(group("palette-group-pages")!).getByText("Insights")).toBeInTheDocument();
    } finally {
      layoutState.stored = undefined;
    }
  });

  // Carry-over from #1100: the ranking reads the menu name too.
  // Sabotage probe: drop `p.menu.label` from the ranked names → "modelle"/"models" finds nothing, red.
  it("finds a page by its menu name ('models')", () => {
    renderPalette();
    fireEvent.change(input(), { target: { value: "models" } });
    fireEvent.click(within(group("palette-group-pages")!).getByText("Models"));
    expect(nav.push).toHaveBeenCalledWith("/runtimes");
  });
});
