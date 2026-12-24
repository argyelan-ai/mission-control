import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useAppStore, useNotificationStore } from "@/lib/store";
import type { HeadRun } from "@/lib/heads";
import type { Agent } from "@/lib/types";

// Task #20 (pre-chat) / Task B6 (chat rebuild): the Sessions page restores
// the last-viewed agent from localStorage, with ?agent=<id> (from the
// Agents list "open session" button) taking precedence.
const nav = vi.hoisted(() => ({
  searchParamsString: "",
  replaced: [] as string[],
  pushed: [] as string[],
  backs: 0,
}));
// The draft's send path talks to the record through `sendToChat` — a named
// import the page uses directly, so it is replaced here (the rest of the
// module stays real).
type SendToChatMock = import("vitest").Mock<(agentId: string, chatId: string, text: string) => Promise<unknown>>;
const record = vi.hoisted(() => ({
  sendToChat: null as unknown as SendToChatMock,
  draftRejected: 0,
}));
vi.mock("@/components/chat/useRecordChat", async () => {
  const actual = await vi.importActual<typeof import("@/components/chat/useRecordChat")>(
    "@/components/chat/useRecordChat",
  );
  const { vi: v } = await import("vitest");
  record.sendToChat = v.fn((_a: string, _c: string, _t: string) => Promise.resolve(undefined as unknown)) as SendToChatMock;
  return { ...actual, sendToChat: (a: string, c: string, t: string) => record.sendToChat(a, c, t) };
});
// The first line of a chat begun in the core goes through the core's own
// route (lib/coreChatStart.ts) — replaced here, like `sendToChat` above.
type CoreSendMock = import("vitest").Mock<(chatId: string, text: string) => Promise<unknown>>;
const core = vi.hoisted(() => ({ send: vi.fn((_c: string, _t: string) => Promise.resolve(undefined as unknown)) as CoreSendMock, forget: vi.fn(), signals: [] as (AbortSignal | undefined)[] }));
vi.mock("@/lib/coreChatStart", () => ({ sendIntoCoreChat: (c: string, t: string, _f?: unknown, sig?: AbortSignal) => (core.signals.push(sig), core.send(c, t)), forgetCoreSend: (c: string, t: string) => core.forget(c, t) }));
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(nav.searchParamsString),
  usePathname: () => "/sessions",
  // Like Next: replace()/push() change what useSearchParams reports.
  useRouter: () => ({
    replace: (url: string) => { nav.replaced.push(url); nav.searchParamsString = url.split("?")[1] ?? ""; },
    push: (url: string) => { nav.pushed.push(url); nav.searchParamsString = url.split("?")[1] ?? ""; },
    back: () => { nav.backs += 1; },
  }),
}));

// AppShell (auth guard, Sidebar, TopBar, CommandPalette, VoiceProvider, …)
// is unrelated to the restore/persist behavior under test — mocking it out
// keeps this test focused on SessionsPage's own logic instead of AppShell's
// auth/localStorage/SSE dependency chain.
vi.mock("@/components/layout/AppShell", () => ({
  default: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));

// useTerminalRemountSignal opens a real EventSource per selected agent —
// irrelevant here, and jsdom has no EventSource implementation.
vi.mock("@/hooks/useTerminalRemountSignal", () => ({
  useTerminalRemountSignal: () => {},
}));

vi.mock("@xterm/xterm", () => ({ Terminal: class {} }));
vi.mock("@/components/shared/BrowserLiveView", () => ({
  BrowserLiveView: () => <div data-testid="browser-live-view-stub">Browser-Panel</div>,
}));

// DiffPanel owns its own TanStack Query fetch (api.chat.diff) — unrelated to
// "does the panel rail switch which panel is shown," which is what this
// suite tests. A thin stub keeps it hermetic; DiffPanel's own scope-switch/
// polling/empty-state behavior is covered by DiffPanel.test.tsx.
vi.mock("@/components/chat/DiffPanel", () => ({
  DiffPanel: ({ agentId, compact }: { agentId: string; compact?: boolean }) => (
    <div data-testid="diff-panel-stub" data-compact={compact ? "true" : undefined}>Diff-Panel: {agentId}</div>
  ),
}));

// TerminalPanel pulls in the real xterm/WebSocket/scaling machinery, all
// irrelevant to "does the panel rail switch which panel is shown" — a thin
// stub keeps this suite hermetic (that machinery is exercised elsewhere via
// TerminalPanel's own move-not-rewrite from the pre-chat page).
vi.mock("@/components/chat/TerminalPanel", async () => {
  const actual = await vi.importActual<typeof import("@/components/chat/TerminalPanel")>(
    "@/components/chat/TerminalPanel"
  );
  return {
    ...actual,
    TerminalPanel: ({ agent }: { agent: { name: string } }) => (
      <div data-testid="terminal-panel-stub">Terminal-Panel: {agent.name}</div>
    ),
  };
});

// ChatView owns its own transcript fetch/SSE plumbing (useChatStream) —
// unrelated to sidebar restore/persist behavior and would otherwise fire
// unmocked network calls (api.chat.history) plus reach for EventSource,
// which jsdom doesn't implement. A thin stub keeps this suite hermetic; the
// chat rendering itself (incl. the Chat/Terminal header toggle swapping
// content and no-transcript agents forcing terminal mode) is covered by
// ChatView.test.tsx. This stub surfaces just enough of `hasTranscript` and
// `centerView`/`onCenterViewChange` for the page-level tests below, which
// only care that sessions/page.tsx computes and wires those props/persists
// them correctly — not how ChatView renders once it has them.
vi.mock("@/components/chat/ChatView", () => ({
  ChatView: ({
    agent,
    head,
    hasTranscript,
    centerView,
    onCenterViewChange,
    onBack,
    workingOn,
    voiceOnScreen,
    activePanel,
    onTogglePanel,
    onOpenChat,
    onChatMissing,
    onJumpDone,
    draft,
  }: {
    onJumpDone?: () => void;
    draft?: { chip: React.ReactNode; onSend: (text: string) => Promise<void> } | null;
    onOpenChat?: (chatId: string) => void;
    onChatMissing?: () => void;
    voiceOnScreen?: boolean;
    activePanel?: string | null;
    onTogglePanel?: (panel: string | null) => void;
    agent: { name: string } | null;
    head?: { run_id: string; title: string | null } | null;
    hasTranscript: boolean;
    centerView: string;
    onCenterViewChange: (v: string) => void;
    onBack?: () => void;
    workingOn?: { taskId: string; title: string } | null;
  }) => (
    <div data-testid="chat-view-stub" data-voice-on-screen={String(voiceOnScreen ?? true)}>
      {onJumpDone && (
        <button type="button" onClick={onJumpDone}>
          Stub Jump Done
        </button>
      )}
      {/* "New chat" draft (P4): the chip above the composer and the first
          send — what ChatView does with them is ChatView.draft.test.tsx. */}
      {draft && (
        <div data-testid="chat-view-draft">
          {draft.chip}
          <button
            type="button"
            onClick={() => {
              draft.onSend("Sag PONG").catch(() => {
                record.draftRejected += 1;
              });
            }}
          >
            Draft Send
          </button>
          <button
            type="button"
            onClick={() => {
              draft.onSend("Zweite Zeile").catch(() => {
                record.draftRejected += 1;
              });
            }}
          >
            Draft Send Second
          </button>
        </div>
      )}
      {/* Heads in Chats (PR 2): the page's own `selectedHeadRun` resolution
          (recent list vs. the one-off fallback fetch) is observable here. */}
      <span data-testid="chat-view-head">{head ? `Head: ${head.run_id}` : ""}</span>
      <span>{agent ? `Chat: ${agent.name}` : "Chat: none"}</span>
      <span data-testid="chat-view-has-transcript">{String(hasTranscript)}</span>
      <span data-testid="chat-view-center">{centerView}</span>
      <span data-testid="chat-view-working-on">{workingOn ? `${workingOn.taskId}|${workingOn.title}` : ""}</span>
      {/* The agent object the page hands down — the context line, the
          transcript gate and TerminalPanel all read from it, so whether it is
          the live row or a stale click-time snapshot is observable here. */}
      <span data-testid="chat-view-agent-task">{(agent as { current_task_id?: string | null })?.current_task_id ?? ""}</span>
      <span data-testid="chat-view-agent-status">{(agent as { status?: string })?.status ?? ""}</span>
      {/* The composer pill's anchor — the overlaid panel stops above it. */}
      <div data-testid="composer-dropzone" />
      <button
        type="button"
        onClick={() => onCenterViewChange(centerView === "chat" ? "terminal" : "chat")}
      >
        Toggle Center View
      </button>
      {/* The real back chevron lives in ChatView's header (covered by
          ChatView.test.tsx). What the PAGE owes is a reaction to `onBack`:
          returning to the list screen. This stands in for that trigger. */}
      {onBack && (
        <button type="button" onClick={onBack}>
          Stub Back
        </button>
      )}
      {/* A `/new` that came back as a new chat (201 newChat) — ChatView
          calls this; covered by ChatView.further.test.tsx. */}
      {onOpenChat && (
        <button type="button" onClick={() => onOpenChat("chat-9")}>
          Stub Open Chat
        </button>
      )}
      {/* `?chat=` names a chat the record does not have — ChatView calls
          this; covered by ChatView.further.test.tsx. */}
      {onChatMissing && (
        <button type="button" onClick={onChatMissing}>
          Stub Chat Missing
        </button>
      )}
      {/* The header's panel buttons (ADR-099) are ChatView's — covered by
          ChatView.test.tsx and PanelButtons.test.tsx. What the PAGE owes is
          the wiring: which panel is open, and a toggle that opens/closes it. */}
      {onTogglePanel &&
        (["diff", "browser"] as const).map((k) => (
          <button
            key={k}
            type="button"
            aria-pressed={activePanel === k}
            onClick={() => onTogglePanel(activePanel === k ? null : k)}
          >
            {k === "diff" ? "Changes" : "Browser"}
          </button>
        ))}
    </div>
  ),
  // Same shape as chatOptions.ts: catalogue keys, no finished
  // labels — the page only reads `.key` anyway.
  DETAIL_LEVELS: [
    { key: "compact", labelKey: "detailCompact" },
    { key: "normal", labelKey: "detailNormal" },
    { key: "verbose", labelKey: "detailVerbose" },
  ],
  CENTER_VIEWS: [
    { key: "chat", labelKey: "chat" },
    { key: "terminal", labelKey: "terminal" },
  ],
}));

import SessionsPage from "../page";
import { useChatDrawerStore } from "@/lib/chatDrawerStore";
import { C } from "@/lib/colors";
import { RECORD_CHATS_QUERY_KEY } from "@/hooks/useChatSwitch";
import { Refused, Unreachable } from "@/lib/chatCore/transport";
import * as chatHistory from "@/lib/chatHistory";

// Tokens are CSS variables (ADR-087): jsdom keeps the specified inline value,
// so assertions compare against the token from lib/colors.ts directly.

function mkAgent(
  overrides: Partial<Agent> & {
    container_state?: string;
    session_name?: string;
    session_running?: boolean;
    slug?: string | null;
  } = {}
): Agent & {
  container_state: string;
  session_name: string;
  session_running: boolean;
  slug?: string | null;
} {
  return {
    id: "agent-1",
    board_id: null,
    name: "Agent One",
    role: null,
    role_canonical: null,
    emoji: null,
    status: "idle",
    model: null,
    secret_id: null,
    is_board_lead: false,
    heartbeat_config: { interval: "5m", target: "boss" },
    skills: [],
    skill_filter: null,
    cli_plugins: null,
    cli_skills: null,
    mcp_servers: null,
    scopes: [],
    identity_md: null,
    soul_md: null,
    tools_md: null,
    heartbeat_md: null,
    rules_md: null,
    memory_md: null,
    last_seen_at: null,
    last_task_activity_at: null,
    current_task_id: null,
    context_tokens: 0,
    context_max: 200000,
    session_message_count: 0,
    total_tasks_completed: 0,
    total_compactions: 0,
    template_id: null,
    workspace_path: null,
    provision_status: "local",
    provisioned_at: null,
    archived_at: null,
    discord_channel_id: null,
    discord_channel_name: null,
    last_trigger_at: null,
    last_dispatch_error: null,
    run_state: "idle",
    operational_mode: "active",
    agent_runtime: "cli-bridge",
    runtime_id: null,
    pending_runtime_sync: false,
    harness: null,
    runtime_switchable: false,
    runtime_switch_blocked_reason: null,
    created_at: "2026-07-01T00:00:00Z",
    updated_at: "2026-07-01T00:00:00Z",
    container_state: "exited",
    session_name: "agent-one-host",
    session_running: false,
    ...overrides,
  };
}

// Returns the QueryClient alongside the render result so a test can force a
// refetch deterministically instead of waiting out `refetchInterval`.
function renderPage() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    ...render(
      <QueryClientProvider client={qc}>
        <SessionsPage />
      </QueryClientProvider>
    ),
    qc,
  };
}

// The agent's name can legitimately appear twice (the desktop sidebar's
// list item AND the mobile sheet's collapsed-toggle label, both mounted
// regardless of viewport in jsdom) — this resolves to the actual
// `role="option"` row, the one carrying `aria-selected`.
function findOptionRow(name: string): HTMLElement {
  const matches = screen.getAllByText(name);
  const row = matches
    .map((el) => el.closest('[role="option"]'))
    .find((el): el is HTMLElement => el !== null);
  if (!row) throw new Error(`No [role="option"] row found for "${name}"`);
  return row;
}

describe("SessionsPage — last-selected-agent restore", () => {
  // jsdom in this environment has no working localStorage (every other
  // *.test.tsx in the repo hits the same gap and stubs its own — see
  // TasksPage.test.tsx) — a plain in-memory Storage shim, reset per test.
  let store: Record<string, string>;

  beforeEach(() => {
    nav.searchParamsString = "";

    store = {};
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => store[k] ?? null,
        setItem: (k: string, v: string) => { store[k] = v; },
        removeItem: (k: string) => { delete store[k]; },
        clear: () => { store = {}; },
        length: 0,
        key: () => null,
      },
    });

    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One" }),
      mkAgent({ id: "agent-2", name: "Agent Two" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("restores the agent stored under mc-sessions-last-agent when no query param is present", async () => {
    localStorage.setItem("mc-sessions-last-agent", "agent-2");
    renderPage();

    await screen.findAllByText("Agent Two");
    const selectedRow = findOptionRow("Agent Two");
    expect(selectedRow).toHaveAttribute("aria-selected", "true");
    expect(findOptionRow("Agent One")).toHaveAttribute("aria-selected", "false");
  });

  it("prefers ?agent=<id> over the stored value", async () => {
    // agent-1 is both the stored value AND the plain fallback (agents[0]) —
    // using it here wouldn't prove the query param path fired at all.
    // agent-2 has neither in its favor, so only the param can select it.
    localStorage.setItem("mc-sessions-last-agent", "agent-1");
    nav.searchParamsString = "agent=agent-2";
    renderPage();

    await screen.findAllByText("Agent Two");
    expect(findOptionRow("Agent Two")).toHaveAttribute("aria-selected", "true");
    expect(findOptionRow("Agent One")).toHaveAttribute("aria-selected", "false");
  });

  it("persists the selection to localStorage after picking an agent from the list", async () => {
    renderPage();
    await screen.findAllByText("Agent Two");
    const row = findOptionRow("Agent Two");
    fireEvent.click(row);

    await waitFor(() => expect(localStorage.getItem("mc-sessions-last-agent")).toBe("agent-2"));
  });

  it("shows the mocked chat view for the selected agent", async () => {
    localStorage.setItem("mc-sessions-last-agent", "agent-2");
    renderPage();

    await waitFor(() =>
      expect(screen.getByTestId("chat-view-stub")).toHaveTextContent("Chat: Agent Two")
    );
  });
});

describe("SessionsPage — the header's panel buttons switch the panel slot's content (Diff/Browser only)", () => {
  let store: Record<string, string>;

  beforeEach(() => {
    nav.searchParamsString = "";

    store = {};
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => store[k] ?? null,
        setItem: (k: string, v: string) => { store[k] = v; },
        removeItem: (k: string) => { delete store[k]; },
        clear: () => { store = {}; },
        length: 0,
        key: () => null,
      },
    });

    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("no panel is open by default, and Terminal is no longer one of the rail's options", async () => {
    renderPage();
    await screen.findAllByText("Agent One");

    // ADR-099: the strip right of the chat is gone — its buttons live in the
    // chat header now (the stub renders them only from ChatView's props).
    expect(screen.queryByRole("toolbar", { name: "Panels" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Changes" })).toHaveAttribute("aria-pressed", "false");

    expect(screen.queryByRole("button", { name: "Terminal" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("browser-live-view-stub")).not.toBeInTheDocument();
    expect(screen.queryByTestId("diff-panel-stub")).not.toBeInTheDocument();
  });

  it("selecting Browser opens the browser panel", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    await user.click(screen.getByRole("button", { name: "Browser" }));
    expect(await screen.findByTestId("browser-live-view-stub")).toBeInTheDocument();
  });

  it("switching from Diff to Browser replaces the panel content (not both)", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    await user.click(screen.getByRole("button", { name: "Changes" }));
    await screen.findByTestId("diff-panel-stub");

    await user.click(screen.getByRole("button", { name: "Browser" }));
    expect(await screen.findByTestId("browser-live-view-stub")).toBeInTheDocument();
    expect(screen.queryByTestId("diff-panel-stub")).not.toBeInTheDocument();
  });

  // ADR-099: the panel has a drag handle and remembers its width per browser.
  it("the open panel takes the remembered width and carries the drag handle", async () => {
    store["mc.chat.panelWidth"] = "512";
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    await user.click(screen.getByRole("button", { name: "Changes" }));
    const panel = await screen.findByTestId("side-panel");
    expect(panel.style.getPropertyValue("--panel-w")).toBe("512px");
    const handle = screen.getByRole("separator", { name: "Resize panel" });
    expect(panel).toContainElement(handle);
  });

  it("caps a remembered width to the island it is drawn in (chat keeps 400 px)", async () => {
    // jsdom has no layout, so the island's width is given here. (The late
    // attach that broke this in the real browser — AppShell renders the
    // island only after its auth check — is covered by useElementWidth's own
    // test; AppShell is a stub in this file.)
    const real = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.dataset.testid === "chat-island") return { width: 1000, height: 800, top: 0, left: 0, right: 1000, bottom: 800, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
      return real.call(this);
    });
    store["mc.chat.panelWidth"] = "5000";
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    const panel = await screen.findByTestId("side-panel");
    // min(70 % of 1000, 1000 − 400) = 600
    expect(panel.style.getPropertyValue("--panel-w")).toBe("600px");
    expect(screen.getByRole("separator")).toHaveAttribute("aria-valuemax", "600");
  });

  it("lies over the chat when both do not fit, and then carries its own close button on the desktop too", async () => {
    // Real-browser finding (1024 px): the overlaid panel covered the chat
    // header, i.e. the very button that closes it.
    const real = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.dataset.testid === "chat-island") return { width: 620, height: 700, top: 0, left: 0, right: 620, bottom: 700, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
      return real.call(this);
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    const panel = await screen.findByTestId("side-panel");
    expect(panel).toHaveAttribute("data-overlay", "true");
    expect(panel.className).toContain("md:absolute");
    const bar = screen.getByTestId("side-panel-bar");
    expect(bar.className).not.toContain("md:hidden");
    await user.click(within(bar).getByRole("button", { name: "Close panel" }));
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
  });

  it("as an overlay: dims the chat (a click closes), drops the drag handle, short tabs, composer stays free", async () => {
    // Operator finding at 1024 px: the panel lay over the send button, the
    // chat behind it was not dimmed and the handle suggested a drag that
    // could not give the chat its 400 px back.
    const real = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      const box = (top: number, bottom: number, width: number) =>
        ({ width, height: bottom - top, top, left: 0, right: width, bottom, x: 0, y: top, toJSON: () => ({}) }) as DOMRect;
      if (this.dataset.testid === "chat-island") return box(0, 700, 620);
      if (this.dataset.testid === "composer-dropzone") return box(560, 660, 580);
      return real.call(this);
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    const panel = await screen.findByTestId("side-panel");
    expect(panel).toHaveAttribute("data-overlay", "true");
    // no drag handle while it lies over the chat
    expect(screen.queryByRole("separator", { name: "Resize panel" })).toBeNull();
    // the diff tabs get their short labels
    expect(screen.getByTestId("diff-panel-stub")).toHaveAttribute("data-compact", "true");
    // panel and veil end above the composer: island bottom 700 − composer top 560 + 8
    await waitFor(() => expect(panel.style.getPropertyValue("--panel-bottom")).toBe("148px"));
    const veil = screen.getByTestId("side-panel-backdrop");
    expect(veil.style.getPropertyValue("--panel-bottom")).toBe("148px");
    await user.click(veil);
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
  });

  it("side by side: no veil, the drag handle stays, full tab labels", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    await screen.findByTestId("side-panel");
    expect(screen.queryByTestId("side-panel-backdrop")).toBeNull();
    expect(screen.getByRole("separator", { name: "Resize panel" })).toBeInTheDocument();
    expect(screen.getByTestId("diff-panel-stub")).not.toHaveAttribute("data-compact");
  });

  it("side by side, the panel's own title bar stays phone-only (the header buttons close it)", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    expect(await screen.findByTestId("side-panel-bar")).toHaveClass("md:hidden");
  });

  it("dragging stores the new width; double-click forgets it again", async () => {
    store["mc.chat.panelWidth"] = "512";
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Browser" }));
    const handle = await screen.findByRole("separator", { name: "Resize panel" });

    fireEvent.keyDown(handle, { key: "ArrowLeft" });
    expect(store["mc.chat.panelWidth"]).toBe("528");
    expect(screen.getByTestId("side-panel").style.getPropertyValue("--panel-w")).toBe("528px");

    fireEvent.doubleClick(handle);
    expect(store["mc.chat.panelWidth"]).toBeUndefined();
  });

  it("clicking the already-active panel icon collapses the panel", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    await user.click(screen.getByRole("button", { name: "Changes" }));
    await screen.findByTestId("diff-panel-stub");

    await user.click(screen.getByRole("button", { name: "Changes" }));
    expect(screen.queryByTestId("diff-panel-stub")).not.toBeInTheDocument();
  });

  // ── chat.panel registry (ADR-107) ──────────────────────────────────────
  it("drops a stored panel id the registry does not know", async () => {
    store["mc.chat.panel"] = "terminal";
    renderPage();
    await screen.findAllByText("Agent One");
    await screen.findByTestId("chat-view-stub");
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
  });

  it("a stored group panel next to an agent chat opens nothing, reserves nothing and leaves the sidebar alone", async () => {
    store["mc.chat.panel"] = "doc";
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await screen.findByTestId("chat-view-stub");
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
    expect(screen.queryByTestId("side-panel-backdrop")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Changes" })).toHaveAttribute("aria-pressed", "false");
    // Opening a real panel now counts as "first panel": the sidebar is
    // collapsed for it and handed back on close.
    await user.click(screen.getByRole("button", { name: "Changes" }));
    await screen.findByTestId("diff-panel-stub");
    expect(store["mc.chat.sidebar"]).toBe("collapsed");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    expect(store["mc.chat.sidebar"]).toBe("open");
  });

  it("draws any registered panel by its own render, titled by its label", async () => {
    const { chatPanels } = await import("@/extensionPoints/chatPanels");
    const { FlaskConical } = await import("lucide-react");
    const off = chatPanels.register({
      id: "dummy-notes",
      buildingBlock: "core",
      label: { key: "test.missing.dummyNotes", fallback: "Dummy notes" },
      icon: FlaskConical,
      chatKinds: ["agent"],
      trigger: "header",
      render: ({ agent }) => <div data-testid="dummy-panel-body">notes for {agent?.name}</div>,
    });
    try {
      store["mc.chat.panel"] = "dummy-notes";
      renderPage();
      await waitFor(() => expect(screen.getByTestId("dummy-panel-body")).toHaveTextContent("notes for Agent One"));
      expect(screen.getByTestId("side-panel-bar")).toHaveTextContent("Dummy notes");
    } finally {
      off();
    }
  });

  it("a panel that throws shows the quiet error card; the chat stays", async () => {
    const { chatPanels } = await import("@/extensionPoints/chatPanels");
    const { FlaskConical } = await import("lucide-react");
    const Boom = () => {
      throw new Error("boom");
    };
    const off = chatPanels.register({
      id: "dummy-broken",
      buildingBlock: "core",
      label: { key: "test.missing.dummyBroken", fallback: "Broken" },
      icon: FlaskConical,
      chatKinds: ["agent"],
      trigger: "header",
      render: () => <Boom />,
    });
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      store["mc.chat.panel"] = "dummy-broken";
      renderPage();
      await screen.findAllByText("Agent One");
      await waitFor(() => expect(screen.getByText("Chat: Agent One")).toBeInTheDocument());
      expect(screen.getByTestId("building-block-error")).toHaveTextContent("This panel hit an error");
      expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
    } finally {
      off();
      err.mockRestore();
    }
  });

  it("a panel whose render() itself throws is caught by the boundary too", async () => {
    const { chatPanels } = await import("@/extensionPoints/chatPanels");
    const { FlaskConical } = await import("lucide-react");
    const off = chatPanels.register({
      id: "dummy-render-throws",
      buildingBlock: "core",
      label: { key: "test.missing.dummyRenderThrows", fallback: "Render throws" },
      icon: FlaskConical,
      chatKinds: ["agent"],
      trigger: "header",
      render: () => {
        throw new Error("render boom");
      },
    });
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      store["mc.chat.panel"] = "dummy-render-throws";
      renderPage();
      await screen.findAllByText("Agent One");
      await waitFor(() => expect(screen.getByText("Chat: Agent One")).toBeInTheDocument());
      expect(screen.getByTestId("building-block-error")).toHaveTextContent("This panel hit an error");
    } finally {
      off();
      err.mockRestore();
    }
  });

  async function openGroup(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByRole("tab", { name: "Groups" }));
    const row = (await screen.findAllByText("Review room"))
      .map((el) => el.closest("button"))
      .find((b): b is HTMLButtonElement => b !== null);
    await user.click(row!);
  }

  function mockOneGroup() {
    vi.spyOn(api.groups, "list").mockResolvedValue([
      { id: "g-1", name: "Review room", status: "idle", archived_at: null } as never,
    ]);
    vi.spyOn(api.groups, "get").mockResolvedValue({ id: "g-1", name: "Review room", status: "idle", members: [] } as never);
  }

  it("a header panel for group chats gets its button in the real group view and opens there", async () => {
    const { chatPanels } = await import("@/extensionPoints/chatPanels");
    const { FlaskConical } = await import("lucide-react");
    const off = chatPanels.register({
      id: "dummy-group-notes",
      buildingBlock: "core",
      label: { key: "test.missing.dummyGroupNotes", fallback: "Group notes" },
      icon: FlaskConical,
      chatKinds: ["group"],
      trigger: "header",
      render: ({ group }) => <div data-testid="dummy-group-body">notes for {group?.id}</div>,
    });
    try {
      mockOneGroup();
      const user = userEvent.setup();
      renderPage();
      await screen.findAllByText("Agent One");
      await openGroup(user);
      const button = await screen.findByRole("button", { name: "Group notes" });
      expect(button.closest('[data-testid="header-panel-buttons"]')).not.toBeNull();
      await user.click(button);
      expect(await screen.findByTestId("dummy-group-body")).toHaveTextContent("notes for g-1");
    } finally {
      off();
    }
  });

  it("a stored panel hidden in this chat does not pop up in the next one", async () => {
    store["mc.chat.panel"] = "doc";
    mockOneGroup();
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await screen.findByTestId("chat-view-stub");
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
    await openGroup(user);
    await screen.findByTestId("group-chat-view");
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
    expect(store["mc.chat.panel"]).toBeUndefined();
  });

  it("switching from an agent with Changes open to a head closes the panel", async () => {
    vi.spyOn(api.heads, "occupancy").mockResolvedValue({ boxes: {} });
    vi.spyOn(api.heads, "list").mockResolvedValue({
      runs: [{
        run_id: "run-1", task_id: null, title: "Fix flaky retry test", harness: "omp", runtime_slug: "x",
        model: "glm", repo_full_name: null, branch: "b", mode: "fresh", restarted_from: null, box_keys: [],
        created_at: "2026-10-04T09:00:00Z", started_at: "2026-10-04T09:00:00Z", exited_at: null,
        state: "running", reason: null, silent_s: 5, heartbeat_stale: false, step: null, question: null,
        pr_url: null, tmux: null, run_record: false, task_deleted: false,
      }],
      archived_count: 0,
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    await screen.findByTestId("diff-panel-stub");

    const row = (await within(screen.getByTestId("session-list-mobile")).findAllByTestId("head-chat-row"))[0];
    await user.click(row);
    await waitFor(() => expect(screen.getByTestId("chat-view-head")).toHaveTextContent("run-1"));
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
    expect(screen.queryByTestId("diff-panel-stub")).not.toBeInTheDocument();
    expect(store["mc.chat.panel"]).toBeUndefined();
  });

  it("switching from an agent with Changes open to a group closes the panel", async () => {
    vi.spyOn(api.groups, "list").mockResolvedValue([
      { id: "g-1", name: "Review room", status: "idle", archived_at: null } as never,
    ]);
    vi.spyOn(api.groups, "get").mockResolvedValue({ id: "g-1", name: "Review room", status: "idle", members: [] } as never);
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(screen.getByRole("button", { name: "Changes" }));
    await screen.findByTestId("diff-panel-stub");

    await user.click(await screen.findByRole("tab", { name: "Groups" }));
    const row = (await screen.findAllByText("Review room"))
      .map((el) => el.closest("button"))
      .find((b): b is HTMLButtonElement => b !== null);
    await user.click(row!);
    await waitFor(() => expect(screen.queryByTestId("diff-panel-stub")).not.toBeInTheDocument());
    expect(screen.queryByTestId("side-panel")).not.toBeInTheDocument();
    expect(store["mc.chat.panel"]).toBeUndefined();
  });
});

describe("SessionsPage — center view (Chat/Terminal) wiring and hasTranscript derivation", () => {
  let store: Record<string, string>;

  beforeEach(() => {
    nav.searchParamsString = "";

    store = {};
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => store[k] ?? null,
        setItem: (k: string, v: string) => { store[k] = v; },
        removeItem: (k: string) => { delete store[k]; },
        clear: () => { store = {}; },
        length: 0,
        key: () => null,
      },
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("defaults centerView to 'chat' and persists a change to mc.chat.view", async () => {
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByTestId("chat-view-center")).toHaveTextContent("chat");

    await user.click(screen.getByRole("button", { name: "Toggle Center View" }));
    expect(screen.getByTestId("chat-view-center")).toHaveTextContent("terminal");
    await waitFor(() => expect(localStorage.getItem("mc.chat.view")).toBe("terminal"));
  });

  it("restores a persisted mc.chat.view=terminal on load", async () => {
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
    localStorage.setItem("mc.chat.view", "terminal");
    renderPage();

    expect(await screen.findByTestId("chat-view-center")).toHaveTextContent("terminal");
  });

  it("passes hasTranscript=true for a cli-bridge agent", async () => {
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One", agent_runtime: "cli-bridge" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
    renderPage();

    await waitFor(() =>
      expect(screen.getByTestId("chat-view-has-transcript")).toHaveTextContent("true")
    );
  });

  it("passes hasTranscript=false for a non-Boss host agent (Hermes/Jarvis) — ChatView forces terminal mode from this", async () => {
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Hermes", agent_runtime: "host", slug: "hermes" }),
    ]);
    renderPage();

    await waitFor(() =>
      expect(screen.getByTestId("chat-view-has-transcript")).toHaveTextContent("false")
    );
  });

  // An agent with `headless_chat` runs via ACP and writes into the same
  // omp transcript store (spec docs/specs/chat-over-acp.md) — there the chat is
  // the ONLY surface. If the host rule catches it as
  // "no transcript", it sits silently in the terminal, which runs nothing.
  it("passes hasTranscript=true for a headless (ACP) host agent", async () => {
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "acp-one", agent_runtime: "host", slug: "acp-one", headless_chat: true }),
    ]);
    renderPage();

    await waitFor(() =>
      expect(screen.getByTestId("chat-view-has-transcript")).toHaveTextContent("true")
    );
  });

  it("passes hasTranscript=true for the Boss host agent", async () => {
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Boss", agent_runtime: "host", slug: "boss" }),
    ]);
    renderPage();

    await waitFor(() =>
      expect(screen.getByTestId("chat-view-has-transcript")).toHaveTextContent("true")
    );
  });
});

describe("SessionsPage — sidebar collapse (mc.chat.sidebar)", () => {
  let store: Record<string, string>;

  beforeEach(() => {
    nav.searchParamsString = "";

    store = {};
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => store[k] ?? null,
        setItem: (k: string, v: string) => { store[k] = v; },
        removeItem: (k: string) => { delete store[k]; },
        clear: () => { store = {}; },
        length: 0,
        key: () => null,
      },
    });

    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  // The page's own desktop rail left with the new shell (2026-11-18): the
  // shell's left column (ChatSidebar) lists the chats on the desktop.
  it("renders no desktop rail of its own — the shell's column lists the chats", async () => {
    renderPage();
    await screen.findAllByText("Agent One");
    expect(screen.queryByTestId("sidebar-desktop")).toBeNull();
  });

  it("the mobile stack list is unaffected by the desktop collapse state", async () => {
    localStorage.setItem("mc.chat.sidebar", "collapsed");
    renderPage();

    // Desktop rail is collapsed (icon-only, no text). The remaining text node
    // reading "Agent One" belongs to the mobile stack's own list screen — a
    // separate SessionSidebar instance (variant="list") that the rail-only
    // `collapsed` prop never reaches.
    expect(await screen.findByText("Agent One")).toBeInTheDocument();
  });
});

// jsdom in this environment has no working localStorage (see the note on the
// first describe). Installed per describe so no block depends on another
// having run first.
function installLocalStorageShim() {
  let store: Record<string, string> = {};
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (k: string) => store[k] ?? null,
      setItem: (k: string, v: string) => { store[k] = v; },
      removeItem: (k: string) => { delete store[k]; },
      clear: () => { store = {}; },
      length: 0,
      key: () => null,
    },
  });
}

// ── Live agent snapshot ─────────────────────────────────────────────────────
// `selected` is captured when the row is clicked and never changes, while the
// agent queries refetch every 5–10s. Everything downstream (header context
// line, transcript gate, TerminalPanel) must read the LIVE row instead, or it
// keeps describing the agent as it was at click time — a task it has since
// finished, a status it has since left.
describe("SessionsPage — the selected agent follows the live data, not the click-time snapshot", () => {
  beforeEach(() => {
    nav.searchParamsString = "";
    installLocalStorageShim();
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("picks up a changed current task on the next refetch", async () => {
    vi.spyOn(api.agents, "listDockerSessions")
      .mockResolvedValueOnce([mkAgent({ id: "agent-1", name: "Agent One", current_task_id: "task-1" })])
      .mockResolvedValue([mkAgent({ id: "agent-1", name: "Agent One", current_task_id: "task-2" })]);

    const { qc } = renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("chat-view-agent-task")).toHaveTextContent("task-1")
    );

    await qc.invalidateQueries({ queryKey: ["agents", "docker-sessions"] });

    await waitFor(() =>
      expect(screen.getByTestId("chat-view-agent-task")).toHaveTextContent("task-2")
    );
  });

  it("hands the bound task to the chat as its working-on row — by id, never the board's whole list", async () => {
    useAppStore.setState({ activeBoardId: "board-1" });
    type TaskRow = Awaited<ReturnType<typeof api.tasks.get>>;
    const list = vi.spyOn(api.tasks, "list").mockResolvedValue([]);
    const get = vi
      .spyOn(api.tasks, "get")
      .mockResolvedValue({ id: "task-1", title: "Login reparieren" } as unknown as TaskRow);
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One", current_task_id: "task-1" }),
    ]);
    try {
      renderPage();
      await waitFor(() =>
        expect(screen.getByTestId("chat-view-working-on")).toHaveTextContent("task-1|Login reparieren")
      );
      expect(get).toHaveBeenCalledWith("board-1", "task-1");
      // The board's task list is ~1 MB on a busy board (test team 21.11.2026).
      expect(list).not.toHaveBeenCalled();
    } finally {
      useAppStore.setState({ activeBoardId: null });
    }
  });

  it("looks up a task the agent picks up after the first load", async () => {
    useAppStore.setState({ activeBoardId: "board-1" });
    type TaskRow = Awaited<ReturnType<typeof api.tasks.get>>;
    const get = vi
      .spyOn(api.tasks, "get")
      .mockResolvedValue({ id: "task-9", title: "Neu aufgenommen" } as unknown as TaskRow);
    vi.spyOn(api.agents, "listDockerSessions")
      .mockResolvedValueOnce([mkAgent({ id: "agent-1", name: "Agent One", current_task_id: null })])
      .mockResolvedValue([mkAgent({ id: "agent-1", name: "Agent One", current_task_id: "task-9" })]);
    try {
      const { qc } = renderPage();
      await waitFor(() => expect(screen.getByTestId("chat-view-agent-task")).toBeInTheDocument());
      expect(get).not.toHaveBeenCalled();
      await qc.invalidateQueries({ queryKey: ["agents", "docker-sessions"] });
      await waitFor(() =>
        expect(screen.getByTestId("chat-view-working-on")).toHaveTextContent("task-9|Neu aufgenommen")
      );
    } finally {
      useAppStore.setState({ activeBoardId: null });
    }
  });

  it("a bound task of another board (404) is asked a few times, not in a loop", async () => {
    useAppStore.setState({ activeBoardId: "board-1" });
    const get = vi.spyOn(api.tasks, "get").mockRejectedValue(new Error("API 404: Task not found"));
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One", current_task_id: "task-elsewhere" }),
    ]);
    try {
      renderPage();
      await waitFor(() => expect(get).toHaveBeenCalled());
      await new Promise((r) => setTimeout(r, 1500));
      // First load plus the page's "missing → ask again" for this id — a
      // handful at most, and it stops (1.5 s later still the same few).
      expect(get.mock.calls.length).toBeLessThanOrEqual(3);
      expect(screen.getByTestId("chat-view-working-on")).toBeEmptyDOMElement();
    } finally {
      useAppStore.setState({ activeBoardId: null });
    }
  });

  it("picks up a changed status on the next refetch", async () => {
    vi.spyOn(api.agents, "listDockerSessions")
      .mockResolvedValueOnce([mkAgent({ id: "agent-1", name: "Agent One", status: "idle" })])
      .mockResolvedValue([mkAgent({ id: "agent-1", name: "Agent One", status: "busy" })]);

    const { qc } = renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("chat-view-agent-status")).toHaveTextContent("idle")
    );

    await qc.invalidateQueries({ queryKey: ["agents", "docker-sessions"] });

    await waitFor(() =>
      expect(screen.getByTestId("chat-view-agent-status")).toHaveTextContent("busy")
    );
  });

  it("falls back to the snapshot when the agent disappears from the list", async () => {
    vi.spyOn(api.agents, "listDockerSessions")
      .mockResolvedValueOnce([mkAgent({ id: "agent-1", name: "Agent One", current_task_id: "task-1" })])
      .mockResolvedValue([]);

    const { qc } = renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("chat-view-agent-task")).toHaveTextContent("task-1")
    );

    await qc.invalidateQueries({ queryKey: ["agents", "docker-sessions"] });

    // Deleted or filtered out: keep showing what we last knew rather than
    // blanking the chat out from under the operator.
    await waitFor(() => expect(screen.getByText("Chat: Agent One")).toBeInTheDocument());
    expect(screen.getByTestId("chat-view-agent-task")).toHaveTextContent("task-1");
  });
});

// ── Island tones ────────────────────────────────────────────────────────────
// Operator-directed (taste round 2, reversing the earlier one-surface pass):
// reading a long transcript on near-black was tiring, so the page ground stays
// dark and every island sits a tonal step above it. The mobile list and chat
// screens must carry the SAME tone, or switching between them flashes.
describe("SessionsPage — islands sit a step above the page ground", () => {
  beforeEach(() => {
    nav.searchParamsString = "";
    installLocalStorageShim();
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const BG_SURFACE = C.bgSurface;

  it("puts the desktop chat straight on a ground it does NOT paint itself", async () => {
    renderPage();
    await screen.findAllByText("Agent One");

    const chat = screen.getByTestId("chat-column");
    // Operator 01.12.2026: no lifted chat box on desktop — the island tone
    // only on the phone, transparent from md up; and no frame around it.
    expect(chat.className).toContain("bg-[var(--color-bg-surface)]");
    expect(chat.className).toContain("md:bg-transparent");
    expect(screen.getByTestId("chat-island").className).not.toMatch(/md:border|md:rounded/);

    // Operator finding 2026-08-18: the page background must not paint an opaque
    // surface of its own. When it did (bgDeep), it painted over the app background including the
    // AmbientBackground gradient and stood as hard black around the islands.
    // The background stays transparent, the island keeps its tone step.
    const ground = chat.parentElement?.parentElement as HTMLElement;
    expect(ground.style.background).toBe("");
    expect(ground.style.backgroundColor).toBe("");
    expect(ground.className).not.toMatch(/bg-(deep|dark|base|black)/);
  });

  it("gives the mobile list and chat screens the same tone (no jump on switch)", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    const listGround = screen.getByTestId("session-list-mobile").firstElementChild as HTMLElement;
    expect(listGround.style.background).toBe(BG_SURFACE);

    await user.click(
      within(screen.getByTestId("session-list-mobile")).getByRole("option", { name: /Agent One/ })
    );
    expect(screen.getByTestId("chat-column").className).toContain("bg-[var(--color-bg-surface)]");
  });
});

// ── Mobile stack visibility ─────────────────────────────────────────────────
// Both stack screens stay MOUNTED (the chat must keep its SSE subscription and
// scroll position while the list is up), so the inactive one has to be
// `display: none` — not merely clipped. Clipped-but-in-flow was a real defect:
// the shell column measured scrollHeight 2794 against clientHeight 852, the
// dead screen was reachable by momentum scroll and keyboard focus, and a
// programmatic scroll landed on a fully black viewport.
//
// jsdom computes no layout, so the enforceable invariant here is the class
// contract that produces `display: none`. Exactly one screen may be visible.
describe("SessionsPage — mobile stack keeps only one screen in flow", () => {
  beforeEach(() => {
    nav.searchParamsString = "";
    installLocalStorageShim();
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One", can_start_chat: true }),
      mkAgent({ id: "agent-2", name: "Agent Two", can_start_chat: true }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const list = () => screen.getByTestId("session-list-mobile");
  const chat = () => screen.getByTestId("chat-column");
  const isHidden = (el: HTMLElement) => el.className.split(/\s+/).includes("hidden");

  // MC opens in a chat (ADR-102, operator decision 2026-11-18): with
  // nothing remembered, the first agent's chat — never the list.
  it("opens straight in a chat with the list screen display:none", async () => {
    renderPage();
    await screen.findAllByText("Agent One");

    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(isHidden(list())).toBe(true);
  });

  it("hides the list screen once a session is opened", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    await user.click(within(list()).getByRole("option", { name: /Agent One/ }));

    expect(isHidden(chat())).toBe(false);
    expect(isHidden(list())).toBe(true);
  });

  it("returns to the list screen on back, hiding the chat again", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    await user.click(within(list()).getByRole("option", { name: /Agent One/ }));
    await user.click(screen.getByRole("button", { name: "Stub Back" }));

    expect(isHidden(list())).toBe(false);
    expect(isHidden(chat())).toBe(true);
  });

  it("never leaves both screens in flow at once", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");

    const bothVisible = () => !isHidden(list()) && !isHidden(chat());
    expect(bothVisible()).toBe(false);

    await user.click(await within(list()).findByRole("option", { name: /Agent Two/ }));
    expect(bothVisible()).toBe(false);

    await user.click(screen.getByRole("button", { name: "Stub Back" }));
    expect(bothVisible()).toBe(false);
  });

  it("keeps both screens mounted so the chat's stream and scroll survive the switch", async () => {
    renderPage();
    await screen.findAllByText("Agent One");

    // Hidden, but present — unmounting would drop the SSE subscription and the
    // scroll position every time the operator glances at the list.
    expect(chat()).toBeInTheDocument();
    expect(list()).toBeInTheDocument();
  });

  it("a ?agent= deep link opens the chat screen directly", async () => {
    nav.searchParamsString = "agent=agent-2";
    renderPage();
    await screen.findAllByText("Agent Two");

    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(isHidden(list())).toBe(true);
  });

  // Mobile nav V2: a chip in the ⊕ sheet (or the Chats tab) changes the URL
  // while the page is already open — the screen must follow, once.
  it("a ?agent= link arriving while the page is open opens that chat", async () => {
    const view = renderPage();
    await screen.findAllByText("Agent One");
    await waitFor(() => expect(screen.getByText("Chat: Agent One")).toBeInTheDocument());

    nav.searchParamsString = "agent=agent-2";
    view.rerender(
      <QueryClientProvider client={view.qc}>
        <SessionsPage />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem("mc-recent-chats") ?? "[]")[0]).toMatchObject({ kind: "agent", id: "agent-2" });
  });

  // Search palette → "In messages": the hit's message rides along the
  // page's own URL rewrite, and leaves the URL once ChatView has jumped.
  it("a link with a message keeps &msg= through the arrival, and drops it after the jump", async () => {
    const user = userEvent.setup();
    nav.replaced = [];
    nav.pushed = [];
    nav.searchParamsString = "agent=agent-2&enter=1&msg=e1&msgChat=c1&msgSession=s1";
    renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    await waitFor(() => expect(nav.searchParamsString).not.toContain("enter=1"));
    expect(nav.searchParamsString).toBe("agent=agent-2&msg=e1&msgChat=c1&msgSession=s1");
    await user.click(screen.getByRole("button", { name: "Stub Jump Done" }));
    expect(nav.searchParamsString).toBe("agent=agent-2");
  });

  it("back to the list stays on the list although the URL still names the chat", async () => {
    const user = userEvent.setup();
    nav.searchParamsString = "agent=agent-2";
    renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));

    await user.click(screen.getByRole("button", { name: "Stub Back" }));
    expect(isHidden(list())).toBe(false);
    expect(isHidden(chat())).toBe(true);
  });

  // Live 02.10.2026: chat → back → ⊕ chip to the SAME chat stayed on the
  // list. Back now clears the URL; once the URL names no chat, the next link
  // to that same chat must open it again.
  it("back clears the chat from the URL, and a later link to the same chat opens it again", async () => {
    const user = userEvent.setup();
    nav.replaced = [];
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));

    await user.click(screen.getByRole("button", { name: "Stub Back" }));
    expect(isHidden(chat())).toBe(true);
    // Through Next's router (a native history.replaceState left Next's own
    // search params on the old chat — the live re-test failure).
    expect(nav.replaced).toEqual(["/sessions"]);

    const rerender = () =>
      view.rerender(
        <QueryClientProvider client={view.qc}>
          <SessionsPage />
        </QueryClientProvider>,
      );
    rerender();                              // Next now reports no chat
    nav.searchParamsString = "agent=agent-2"; // the chip to the same chat
    rerender();
    await waitFor(() => expect(isHidden(chat())).toBe(false));
  });

  it("opening a chat from the list remembers it for the Chats tab", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(await within(list()).findByRole("option", { name: /Agent Two/ }));
    expect(JSON.parse(localStorage.getItem("mc-recent-chats") ?? "[]")[0]).toEqual({ kind: "agent", id: "agent-2" });
  });

  // Start in the last chat (operator decision 2026-11-18): "/" redirects
  // here and the remembered chat opens straight away, on the phone too.
  it("a remembered selection opens straight in that chat", async () => {
    localStorage.setItem("mc-sessions-last-agent", "agent-2");
    renderPage();
    await screen.findAllByText("Agent Two");

    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(isHidden(list())).toBe(true);
    expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument();
  });

  // Operator pictures 18.11.2026: the recent list named one agent as newest,
  // the old per-agent key still named another — and that one opened.
  it("the recent-chats list wins over the old last-agent key", async () => {
    localStorage.setItem("mc-sessions-last-agent", "agent-1");
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }, { kind: "agent", id: "agent-1" }]));
    renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    expect(isHidden(chat())).toBe(false);
  });

  // Shell review A1: a group opened earlier must not win over an agent
  // opened after it (the recent list is newest first).
  it("an agent opened after a group is the chat that comes back", async () => {
    vi.spyOn(api.groups, "list").mockResolvedValue([
      { id: "g-1", name: "Review room", status: "idle", archived_at: null } as never,
    ]);
    // members is part of a group: without it the group view crashes the whole page
    // as soon as the answer lands, and that timing decides the test, not the page.
    vi.spyOn(api.groups, "get").mockResolvedValue({ id: "g-1", name: "Review room", status: "idle", members: [] } as never);
    localStorage.setItem("mc-sessions-last-group", "g-1");
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }, { kind: "group", id: "g-1" }]));
    renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    // give the group query its turn — it must not take over
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByTestId("group-chat-view")).toBeNull();
    expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument();
  });

  it("with nothing remembered, the chat it opens becomes the last chat (the drawer marks it)", async () => {
    renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent One")).toBeInTheDocument());
    expect(JSON.parse(localStorage.getItem("mc-recent-chats") ?? "[]")[0]).toMatchObject({ kind: "agent", id: "agent-1" });
  });

  it("a remembered group opens straight in that group", async () => {
    vi.spyOn(api.groups, "list").mockResolvedValue([
      { id: "g-1", name: "Review room", status: "idle", archived_at: null } as never,
    ]);
    // members is part of a group: without it the group view crashes the whole page
    // as soon as the answer lands, and that timing decides the test, not the page.
    vi.spyOn(api.groups, "get").mockResolvedValue({ id: "g-1", name: "Review room", status: "idle", members: [] } as never);
    localStorage.setItem("mc-sessions-last-group", "g-1");
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "group", id: "g-1" }]));
    renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(isHidden(list())).toBe(true);
    // the group itself is on screen, after its answer has landed
    expect(await screen.findByTestId("group-chat-view")).toBeInTheDocument();
    expect(isHidden(chat())).toBe(false);
    expect(isHidden(list())).toBe(true);
  });

  // "New chat" (drawer, desktop column) = ?new=1: an empty draft in the chat
  // column — no picker list over it, on the phone and on the desktop alike.
  it("?new=1 opens the empty draft, not the old agent list", async () => {
    nav.searchParamsString = "new=1";
    localStorage.setItem("mc-sessions-last-agent", "agent-2");
    renderPage();
    await screen.findByTestId("chat-view-draft");

    expect(isHidden(chat())).toBe(false);
    expect(isHidden(list())).toBe(true);
    expect(list().className).toContain("md:hidden");
    expect(screen.getByTestId("chat-island").className).toContain("md:flex");
    expect(screen.queryByTestId("chat-picker-title")).toBeNull();
  });

  it("the old picker address (?pick=1) opens the draft too", async () => {
    nav.searchParamsString = "pick=1";
    renderPage();
    await screen.findByTestId("chat-view-draft");
    expect(isHidden(list())).toBe(true);
  });

  // "All chats" (the quiet link under the chat list): the full list — head
  // runs with their archive, groups and the group archive — on the desktop
  // too, where the shell's column has none of them (critic 28.11.).
  it("?all=1 shows the full list in place of the chat, on the desktop too", async () => {
    nav.searchParamsString = "all=1";
    localStorage.setItem("mc-sessions-last-agent", "agent-2");
    renderPage();
    const title = await screen.findByTestId("all-chats-title");
    expect(title).toHaveTextContent("All chats");
    expect(isHidden(list())).toBe(false);
    expect(list().className).toContain("md:flex");
    expect(list().className).not.toContain("md:hidden");
    expect(screen.getByTestId("chat-island").className).toContain("md:hidden");
    expect(screen.queryByTestId("chat-view-draft")).toBeNull();
  });

  it("a pick in the full list opens that chat and leaves ?all=1", async () => {
    const user = userEvent.setup();
    nav.searchParamsString = "all=1";
    nav.replaced = [];
    renderPage();
    await screen.findByTestId("all-chats-title");
    await user.click(await within(list()).findByRole("option", { name: /Agent Two/ }));
    await waitFor(() => expect(nav.replaced.at(-1)).toBe("/sessions?agent=agent-2"));
  });
});

// ── "New chat" = an empty draft, the agent in a chip (concept P1 + P4) ─────
// The chip offers alive agents that can hold a further chat, dims alive
// agents with only their own chat, and leaves out dead ones. The chat is
// made on the first send: create, send with its id, then the URL becomes
// the real chat's — nothing is made before a send (no empty rows).

describe("SessionsPage — New chat draft", () => {
  const latestToast = () => {
    const all = useNotificationStore.getState().notifications;
    return all.length ? all[all.length - 1] : null;
  };
  const RECENT = new Date(Date.now() - 30_000).toISOString();
  const OLD = new Date(Date.now() - 10 * 24 * 60 * 60 * 1000).toISOString();

  beforeEach(() => {
    nav.searchParamsString = "new=1";
    nav.replaced = [];
    nav.pushed = [];
    record.draftRejected = 0;
    record.sendToChat.mockReset();
    record.sendToChat.mockResolvedValue(undefined);
    installLocalStorageShim();
    useNotificationStore.setState({ notifications: [] });
    useAppStore.setState({ currentUser: { id: "u1", email: "op@example.test", role: "admin" } as never });
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One", can_start_chat: true, container_state: "running" }),
      mkAgent({ id: "agent-2", name: "Nova", harness: "omp", headless_chat: true, can_start_chat: true, container_state: "running" } as never),
      mkAgent({ id: "agent-3", name: "Stopped", can_start_chat: true, container_state: "exited" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([
      mkAgent({ id: "host-1", name: "Boss", agent_runtime: "host", slug: "boss", last_seen_at: RECENT }),
      mkAgent({ id: "host-2", name: "Test Worker", agent_runtime: "host", last_seen_at: OLD }),
      // Alive, but no chat transcript: its "chat" is a terminal — not a chat
      // partner, so the chip never offers it.
      mkAgent({ id: "host-3", name: "Hermes", agent_runtime: "host", slug: "hermes", last_seen_at: RECENT }),
    ]);
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [], enabled: true } as never);
  });

  afterEach(() => {
    useAppStore.setState({ currentUser: null });
    vi.restoreAllMocks();
  });

  const chipButton = () => screen.findByTestId("agent-chip-button");

  it("the chip offers alive agents that can start a chat, dims alive ones with only one chat, hides the dead", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await chipButton());

    const menu = await screen.findByTestId("agent-chip-menu");
    const fresh = within(menu).getAllByTestId("agent-chip-row").map((r) => r.getAttribute("data-agent"));
    const dimmed = within(menu).getAllByTestId("agent-chip-row-dimmed").map((r) => r.getAttribute("data-agent"));
    expect(fresh).toEqual(["agent-1", "agent-2"]);
    expect(dimmed).toEqual(["host-1"]);
    expect(within(menu).getByTestId("agent-chip-row-dimmed")).toHaveTextContent("opens your chat with Boss");
    expect(within(menu).getByTestId("agent-chip-new-group")).toHaveTextContent("New group");
    expect(within(menu).queryByText("Stopped")).toBeNull();
    expect(within(menu).queryByText("Test Worker")).toBeNull();
    expect(within(menu).queryByText("Hermes")).toBeNull();
  });

  it("starts with the last used agent that can start a chat", async () => {
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "host-1" }, { kind: "agent", id: "agent-2" }]));
    renderPage();
    expect(await chipButton()).toHaveTextContent("With Nova");
  });

  it("nothing is made until the first send; then create -> send with its id -> the URL becomes the chat", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    const calls: string[] = [];
    const create = vi.spyOn(api.chatRecord, "createChat").mockImplementation(async (id: string) => {
      calls.push(`create:${id}`);
      return { id: "chat-7" } as never;
    });
    record.sendToChat.mockImplementation(async (agentId: string, chatId: string, text: string) => {
      calls.push(`send:${agentId}:${chatId}:${text}`);
      expect(nav.replaced).toEqual([]);
    });
    const { qc } = renderPage();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    await chipButton();
    expect(create).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Draft Send" }));

    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2&chat=chat-7"]));
    expect(calls).toEqual(["create:agent-2", "send:agent-2:chat-7:Sag PONG"]);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["chat-record", "chats"] });
    expect(nav.pushed).toEqual([]);
    expect(latestToast()).toBeNull();
  });

  it("a send that fails gives the text back (rejects, says so); the retry reuses the chat made", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7" } as never);
    record.sendToChat.mockRejectedValueOnce(new Error("API 500: oops"));
    renderPage();
    await chipButton();

    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1));
    expect(latestToast()?.message).toBe("Couldn't start a new chat — your message is back in the input.");
    expect(nav.replaced).toEqual([]);

    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2&chat=chat-7"]));
    expect(create).toHaveBeenCalledTimes(1);
    expect(latestToast()?.dismissed).toBe(true); // no longer true over the chat that opened
  });

  it("record switched off: the chip says so before typing, and a send goes into the agent's own chat", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [], enabled: false } as never);
    const create = vi.spyOn(api.chatRecord, "createChat");
    const sendText = vi.spyOn(api.chat, "sendText").mockResolvedValue(undefined as never);
    renderPage();
    await waitFor(async () => expect(await chipButton()).toHaveTextContent("New chats are off — your chat with Nova opens."));

    await user.click(screen.getByRole("button", { name: "Draft Send" }));

    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2"]));
    expect(sendText).toHaveBeenCalledWith("agent-2", "Sag PONG");
    expect(create).not.toHaveBeenCalled();
    expect(record.sendToChat).not.toHaveBeenCalled();
  });

  it("no admin: the same honest chip, no chat is made", async () => {
    useAppStore.setState({ currentUser: { id: "u2", email: "v@example.test", role: "operator" } as never });
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    const create = vi.spyOn(api.chatRecord, "createChat");
    renderPage();
    expect(await chipButton()).toHaveTextContent("New chats are off — your chat with Nova opens.");
    expect(create).not.toHaveBeenCalled();
  });

  it("a dimmed row opens that agent's own chat in place of the draft", async () => {
    const user = userEvent.setup();
    const create = vi.spyOn(api.chatRecord, "createChat");
    renderPage();
    await user.click(await chipButton());
    await user.click(await screen.findByTestId("agent-chip-row-dimmed"));

    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=host-1"]));
    expect(create).not.toHaveBeenCalled();
  });

  it("picking another agent in the chip makes the chat for that agent", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-1" } as never);
    renderPage();
    await user.click(await chipButton());
    const menu = await screen.findByTestId("agent-chip-menu");
    await user.click(within(menu).getByRole("menuitemradio", { name: /Agent One/ }));
    expect(await chipButton()).toHaveTextContent("With Agent One");

    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-1&chat=chat-1"]));
    expect(create).toHaveBeenCalledWith("agent-1");
  });

  it("two quick sends while the chat is still being made: ONE chat, both lines into it, in order", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    let finish: (v: unknown) => void = () => {};
    const create = vi.spyOn(api.chatRecord, "createChat").mockImplementation(
      () => new Promise((resolve) => { finish = resolve; }) as never,
    );
    const sent: string[] = [];
    record.sendToChat.mockImplementation(async (_a: string, chatId: string, text: string) => {
      sent.push(`${chatId}:${text}`);
    });
    renderPage();
    await chipButton();

    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    finish({ id: "chat-7" });

    await waitFor(() => expect(sent).toHaveLength(2));
    expect(create).toHaveBeenCalledTimes(1);
    expect(sent).toEqual(["chat-7:Sag PONG", "chat-7:Sag PONG"]);
    expect(record.draftRejected).toBe(0);
    expect(new Set(nav.replaced)).toEqual(new Set(["/sessions?agent=agent-2&chat=chat-7"]));
  });

  it("the second line waits for the first, even when the first has to retry a starting agent", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7" } as never);
    const delivered: string[] = [];
    let first = true;
    record.sendToChat.mockImplementation(async (_a: string, _c: string, text: string) => {
      if (first) {
        first = false;
        throw new Error("API 409: agent_starting");
      }
      delivered.push(text);
    });
    renderPage();
    await chipButton();

    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await user.click(screen.getByRole("button", { name: "Draft Send Second" }));

    await waitFor(() => expect(delivered).toHaveLength(2), { timeout: 6000 });
    expect(delivered).toEqual(["Sag PONG", "Zweite Zeile"]);
  }, 10_000);

  it("while the record has not answered yet, the chip claims nothing and a send waits for it", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    let answer: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(
      () => new Promise((resolve) => { answer = resolve; }) as never,
    );
    const create = vi.spyOn(api.chatRecord, "createChat");
    const sendText = vi.spyOn(api.chat, "sendText").mockResolvedValue(undefined as never);
    renderPage();
    const chip = await chipButton();
    expect(chip).toHaveTextContent("Nova");
    expect(chip).not.toHaveTextContent("With Nova");
    expect(chip).not.toHaveTextContent("New chats are off");

    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(create).not.toHaveBeenCalled();
    expect(sendText).not.toHaveBeenCalled();

    // The record says it is off: the line goes quietly into the own chat.
    answer({ chats: [], enabled: false });
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2"]));
    expect(sendText).toHaveBeenCalledWith("agent-2", "Sag PONG");
    expect(create).not.toHaveBeenCalled();
    expect(latestToast()).toBeNull();
  });

  it("leaving the page while the chat is made: the late answer does not navigate", async () => {
    const user = userEvent.setup();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    let finish: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "createChat").mockImplementation(
      () => new Promise((resolve) => { finish = resolve; }) as never,
    );
    const { unmount } = renderPage();
    await chipButton();
    await user.click(screen.getByRole("button", { name: "Draft Send" }));

    unmount();
    finish({ id: "late" });
    await new Promise((r) => setTimeout(r, 20));
    expect(nav.replaced).toEqual([]);
  });
});

// ── The new chat view (preview): its door and where "New chat" begins ────────

describe("SessionsPage — the new chat view's door (preview)", () => {
  const latestToast = () => {
    const all = useNotificationStore.getState().notifications;
    return all.length ? all[all.length - 1] : null;
  };
  const RECENT = new Date(Date.now() - 30_000).toISOString();
  const rec = (over: Record<string, unknown>) => ({
    id: "c-9", title: "Nova", harness: "omp", model: null, nativeSessionId: null, pinned: false,
    legacyAgentId: "agent-2", agentDefault: false, archived: false,
    lastActivityAt: null, createdAt: null, core: false, ...over,
  });
  let preview: unknown = null;

  beforeEach(() => {
    nav.searchParamsString = "";
    nav.replaced = [];
    nav.pushed = [];
    record.draftRejected = 0;
    record.sendToChat.mockReset();
    record.sendToChat.mockResolvedValue(undefined);
    core.send.mockReset();
    core.forget.mockReset();
    core.signals = [];
    core.send.mockResolvedValue(undefined);
    preview = null;
    installLocalStorageShim();
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "agent-2" }]));
    useNotificationStore.setState({ notifications: [] });
    useAppStore.setState({ currentUser: { id: "u1", email: "op@example.test", role: "admin" } as never });
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-2", name: "Nova", harness: "omp", headless_chat: true, can_start_chat: true, container_state: "running" } as never),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([
      mkAgent({ id: "host-1", name: "Boss", agent_runtime: "host", slug: "boss", last_seen_at: RECENT }),
    ]);
    vi.spyOn(api.settings, "get").mockImplementation(async (key: string) => ({ key, value: key === "chat.view" ? preview : null }));
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [], enabled: true, coreOn: true });
  });

  afterEach(() => {
    useAppStore.setState({ currentUser: null });
    vi.restoreAllMocks();
  });

  it("an address of today's view that names a chat in the core goes on to the new view — a further chat and an agent's own chat", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({
      chats: [rec({ core: true }), rec({ id: "d-2", agentDefault: true, core: true })],
      enabled: true,
      coreOn: true,
    });
    nav.searchParamsString = "agent=agent-2&chat=c-9&msg=e-1";
    const first = renderPage();
    // A search hit keeps its message; a link from outside keeps its marker (the phone puts the list beneath).
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=c-9&msg=e-1"]));
    first.unmount();
    nav.searchParamsString = "agent=agent-2&enter=1";
    renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=c-9&msg=e-1", "/chat?id=d-2&enter=1"]));
  });

  it("preview on: a core chat's address never shows today's view first (it would drop `&chat=` as missing); it says it is opening", async () => {
    preview = { preview: true };
    let answer: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => new Promise((r) => { answer = r; }) as never);
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    renderPage();
    expect(await screen.findByTestId("door-wait")).toHaveTextContent("Opening the chat…");
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByText("Chat: Nova")).toBeNull();
    answer({ chats: [rec({ core: true })], enabled: true, coreOn: true });
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=c-9"]));
    expect(screen.queryByText("Chat: Nova")).toBeNull();
  });

  it("preview off and no chat of the core known yet: the address opens today's view AT ONCE, as before; the door moves it only if the list says so later", async () => {
    let answer: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => new Promise((r) => { answer = r; }) as never);
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    renderPage();
    expect(await screen.findByText("Chat: Nova", undefined, { timeout: 500 })).toBeInTheDocument();
    expect(screen.queryByTestId("door-wait")).toBeNull();
    answer({ chats: [rec({ core: true })], enabled: true, coreOn: true });
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=c-9"]));
  });

  it("a list that never answers holds the chat at most a moment (2 s), then it opens as today", async () => {
    preview = { preview: true };
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => new Promise(() => {}) as never);
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    renderPage();
    await new Promise((r) => setTimeout(r, 1000));
    expect(screen.queryByText("Chat: Nova")).toBeNull();
    expect(await screen.findByText("Chat: Nova", undefined, { timeout: 3000 })).toBeInTheDocument();
    expect(nav.replaced.some((u) => u.startsWith("/chat"))).toBe(false);
  });

  it("the last chat restored on a bare /sessions goes through the door too", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({
      chats: [rec({ id: "d-2", agentDefault: true, core: true })],
      enabled: true,
      coreOn: true,
    });
    renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=d-2"]));
    expect(screen.queryByText("Chat: Nova")).toBeNull();
  });

  it("a chat outside the core opens where it did, also when the list cannot be read", async () => {
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [rec({})], enabled: true, coreOn: true });
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    const first = renderPage();
    expect(await screen.findByText("Chat: Nova")).toBeInTheDocument();
    expect(nav.replaced.some((u) => u.startsWith("/chat"))).toBe(false);
    first.unmount();
    vi.spyOn(api.chatRecord, "listChats").mockRejectedValue(new Error("API 404: chat_record_disabled"));
    renderPage();
    expect(await screen.findByText("Chat: Nova")).toBeInTheDocument();
    expect(nav.replaced.some((u) => u.startsWith("/chat"))).toBe(false);
  });

  it("preview on, the list fails (503) for an address with a further chat: the address stays, no chat opens, it says so and offers to try again", async () => {
    preview = { preview: true };
    const list = vi.spyOn(api.chatRecord, "listChats").mockRejectedValue(new Error("API 503: down"));
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    const user = userEvent.setup();
    renderPage();
    expect(await screen.findByTestId("door-failed")).toHaveTextContent("This chat can't be opened right now: the chat list can't be read.");
    expect(screen.queryByText("Chat: Nova")).toBeNull();
    expect(nav.replaced).toEqual([]);
    expect(nav.pushed).toEqual([]);
    list.mockResolvedValue({ chats: [rec({ core: true })], enabled: true, coreOn: true });
    await user.click(within(screen.getByTestId("door-failed")).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=c-9"]));
  });

  it.each([
    ["the list fails (503)", () => Promise.reject(new Error("API 503: down"))],
    ["the list never answers", () => new Promise(() => {})],
  ])("preview off, %s: the address opens the chat at once, as before", async (_name, answer) => {
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(answer as never);
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    renderPage();
    expect(await screen.findByText("Chat: Nova")).toBeInTheDocument();
    expect(screen.queryByTestId("door-failed")).toBeNull();
    expect(screen.queryByTestId("door-wait")).toBeNull();
    expect(nav.replaced.some((u) => u.startsWith("/chat"))).toBe(false);
  });

  it("preview off: the draft has no view choice and makes today's chat exactly as before", async () => {
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7" } as never);
    renderPage();
    await screen.findByTestId("agent-chip-button");
    expect(screen.queryByTestId("draft-view-choice")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2&chat=chat-7"]));
    expect(create.mock.calls).toEqual([["agent-2"]]);
    expect(core.send).not.toHaveBeenCalled();
  });

  it("preview on: the draft begins a chat in the core by default — made with core:true, first line through the core, opened in the new view", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    const calls: string[] = [];
    const create = vi.spyOn(api.chatRecord, "createChat").mockImplementation(async (id: string, options?: { core?: boolean }) => {
      calls.push(`create:${id}:${options?.core === true}`);
      return { id: "chat-7", core: true } as never;
    });
    core.send.mockImplementation(async (chatId: string, text: string) => void calls.push(`core:${chatId}:${text}`));
    renderPage();
    const choice = await screen.findByTestId("draft-view-choice");
    expect(within(choice).getByRole("radio", { name: "New view" })).toHaveAttribute("aria-checked", "true");
    expect(within(choice).getByRole("radio", { name: "Today's view" })).toHaveAttribute("aria-checked", "false");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
    expect(calls).toEqual(["create:agent-2:true", "core:chat-7:Sag PONG"]);
    expect(record.sendToChat).not.toHaveBeenCalled();
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("preview on: the made chat goes into the list at once, so /chat shows it without waiting for the list", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", title: "New chat", legacyAgentId: "agent-2", core: true } as never);
    const { qc } = renderPage();
    let cached: { chats: { id: string; core?: boolean; legacyAgentId?: string | null }[] } | undefined;
    core.send.mockImplementation(async () => void (cached = qc.getQueryData(["chat-record", "chats"])));
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
    expect(cached?.chats.find((c) => c.id === "chat-7")).toMatchObject({ core: true, legacyAgentId: "agent-2" });
  });

  it("preview on: an empty core chat of the agent in the list (another tab's, still uploading) is never taken; the draft makes its own", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [rec({ id: "other-1", core: true })], enabled: true, coreOn: true });
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", core: true } as never);
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
    expect(create).toHaveBeenCalledTimes(1);
    expect(core.send).toHaveBeenCalledWith("chat-7", "Sag PONG");
    expect(core.send).not.toHaveBeenCalledWith("other-1", expect.anything());
  });

  it("preview on, the choice on screen, the setting does not answer in time: nothing is sent, the line above the field says so", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    let reads = 0;
    vi.spyOn(api.settings, "get").mockImplementation(async (key: string) => {
      if (key !== "chat.view") return { key, value: null } as never;
      reads += 1;
      // The first read shows the choice; the fresh one at the send is silent.
      if (reads > 1) await new Promise(() => {});
      return { key, value: { preview: true } } as never;
    });
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7" } as never);
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1), { timeout: 4000 });
    expect(screen.getByTestId("draft-refusal")).toHaveTextContent("It couldn't be checked that the new view is on, so nothing was sent.");
    expect(create).not.toHaveBeenCalled();
    expect(record.sendToChat).not.toHaveBeenCalled();
    expect(nav.replaced).toEqual([]);
  });

  it("preview on, today's chat open from its address: a failed RE-read of the list keeps it open (no notice over it)", async () => {
    preview = { preview: true };
    const list = vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [rec({})], enabled: true, coreOn: true });
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    const { qc } = renderPage();
    expect(await screen.findByText("Chat: Nova")).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 300)); // the page has settled
    const view = screen.getByTestId("chat-view-stub");
    list.mockRejectedValue(new Error("API 503: down"));
    await qc.refetchQueries({ queryKey: RECORD_CHATS_QUERY_KEY });
    await waitFor(() => expect(qc.getQueryState(RECORD_CHATS_QUERY_KEY)?.status).toBe("error"));
    expect(screen.queryByTestId("door-failed")).toBeNull();
    expect(screen.getByTestId("chat-view-stub")).toBe(view);
    expect(screen.getByText("Chat: Nova")).toBeInTheDocument();
  });

  it("sent before the setting and the list have answered: the send waits for both (bounded), then begins it in the core", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    // A slow server: every request waits until it is ready, then all answer.
    let settingReady: () => void = () => {};
    const setting = new Promise<void>((r) => { settingReady = r; });
    vi.spyOn(api.settings, "get").mockImplementation(async (key: string) => {
      if (key !== "chat.view") return { key, value: null } as never;
      await setting;
      return { key, value: { preview: true } } as never;
    });
    let listReady: () => void = () => {};
    const list = new Promise<void>((r) => { listReady = r; });
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(async () => {
      await list;
      return { chats: [], enabled: true, coreOn: true } as never;
    });
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", core: true } as never);
    renderPage();
    await screen.findByTestId("agent-chip-button");
    expect(screen.queryByTestId("draft-view-choice")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    settingReady();
    listReady();
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
    expect(create.mock.calls).toEqual([["agent-2", { core: true }]]);
  });

  it("each fresh draft begins with the new view, also after today's was chosen in the last one", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    const page = renderPage();
    const choice = await screen.findByTestId("draft-view-choice");
    await user.click(within(choice).getByRole("radio", { name: "Today's view" }));
    nav.searchParamsString = "agent=agent-2";
    page.rerender(<QueryClientProvider client={page.qc}><SessionsPage /></QueryClientProvider>);
    await waitFor(() => expect(screen.queryByTestId("draft-view-choice")).toBeNull());
    nav.searchParamsString = "new=1";
    page.rerender(<QueryClientProvider client={page.qc}><SessionsPage /></QueryClientProvider>);
    const again = await screen.findByTestId("draft-view-choice");
    expect(within(again).getByRole("radio", { name: "New view" })).toHaveAttribute("aria-checked", "true");
  });

  it("a first line that hangs: after the creation's own limit the text comes back, and the next send is not held", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      preview = { preview: true };
      nav.searchParamsString = "new=1";
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", core: true } as never);
      core.send.mockImplementationOnce(() => new Promise(() => {}));
      renderPage();
      await screen.findByTestId("draft-view-choice");
      await user.click(screen.getByRole("button", { name: "Draft Send" }));
      await vi.advanceTimersByTimeAsync(15_500);
      await waitFor(() => expect(record.draftRejected).toBe(1));
      expect(latestToast()?.message).toBe("Couldn't start a new chat — your message is back in the input.");
      expect(latestToast()?.dismissed).toBe(false);
      // Aborted at the limit, and its message id kept (not forgotten): a late
      // success the server stored is known as the same message on the repeat.
      expect(core.signals[0]?.aborted).toBe(true);
      expect(core.forget).not.toHaveBeenCalled();
      await user.click(screen.getByRole("button", { name: "Draft Send" }));
      await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
      expect(core.forget).toHaveBeenCalledWith("chat-7", "Sag PONG");
      // The repeat went through: the failure toast no longer stands over the new chat.
      expect(latestToast()?.dismissed).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("a retry after a failed first line, the preview switched off meanwhile (another tab): the same core chat again, never a second chat in today's view", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", core: true } as never);
    core.send.mockRejectedValueOnce(new Error("refused: 503 agent_unreachable"));
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1));
    preview = null; // turned off in another tab: the fresh read at the send says so
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
    expect(create).toHaveBeenCalledTimes(1);
    expect(create).toHaveBeenCalledWith("agent-2", { core: true });
    expect(record.sendToChat).not.toHaveBeenCalled();
    expect(core.send).toHaveBeenCalledTimes(2);
  });

  it("a send that answers after the person left its draft and opened a new one: it never pulls them out of the new draft", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    let answer: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "createChat").mockImplementation(() => new Promise((r) => { answer = r; }) as never);
    const page = renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    nav.searchParamsString = "all=1";
    page.rerender(<QueryClientProvider client={page.qc}><SessionsPage /></QueryClientProvider>);
    nav.searchParamsString = "new=1";
    page.rerender(<QueryClientProvider client={page.qc}><SessionsPage /></QueryClientProvider>);
    await screen.findByTestId("chat-view-draft");
    answer({ id: "chat-7", core: true });
    await waitFor(() => expect(core.send).toHaveBeenCalledWith("chat-7", "Sag PONG"));
    await new Promise((r) => setTimeout(r, 50));
    expect(nav.replaced).toEqual([]);
    expect(screen.getByTestId("chat-view-draft")).toBeInTheDocument();
  });

  it("a core chat's address typed or bookmarked: the door carries the entry marker, so the phone puts the list beneath the chat", async () => {
    vi.spyOn(chatHistory, "takeDirectLoad").mockReturnValue(true);
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [rec({ core: true })], enabled: true, coreOn: true });
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=c-9&enter=1"]));
  });

  it("the record's list never answers and a line is sent: after the limit the text comes back, nothing is sent (it never hangs)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      nav.searchParamsString = "new=1";
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => new Promise(() => {}) as never);
      const create = vi.spyOn(api.chatRecord, "createChat");
      const plain = vi.spyOn(api.chat, "sendText");
      renderPage();
      await screen.findByTestId("chat-view-draft");
      await user.click(screen.getByRole("button", { name: "Draft Send" }));
      await vi.advanceTimersByTimeAsync(15_500);
      await waitFor(() => expect(record.draftRejected).toBe(1));
      expect(latestToast()?.message).toBe("Couldn't start a new chat — your message is back in the input.");
      expect(create).not.toHaveBeenCalled();
      expect(plain).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a creation that hangs past the limit: the text comes back, and the next send waits for that same creation (never a second chat)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      preview = { preview: true };
      nav.searchParamsString = "new=1";
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      let answer: (v: unknown) => void = () => {};
      const create = vi.spyOn(api.chatRecord, "createChat").mockImplementation(() => new Promise((r) => { answer = r; }) as never);
      renderPage();
      await screen.findByTestId("draft-view-choice");
      await user.click(screen.getByRole("button", { name: "Draft Send" }));
      await vi.advanceTimersByTimeAsync(15_500);
      await waitFor(() => expect(record.draftRejected).toBe(1));
      await user.click(screen.getByRole("button", { name: "Draft Send" }));
      answer({ id: "chat-7", core: true });
      await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
      expect(create).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("the send of the first line refused as unreachable (a 503 from the core's transport): the line above the field says why", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", core: true } as never);
    core.send.mockRejectedValueOnce(new Unreachable("HTTP 503", {}, { reason: "agent_unreachable" }));
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1));
    expect(screen.getByTestId("draft-refusal")).toHaveTextContent("The agent didn't answer, so the chat couldn't begin.");
    expect(latestToast()).toBeNull();
  });

  it("the same refusal as the transport's Refused (reason in `.reason`): the line says why", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", core: true } as never);
    core.send.mockRejectedValueOnce(Object.assign(new Refused(409, "no_journal"), { message: "refused" }));
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1));
    expect(screen.getByTestId("draft-refusal")).toHaveTextContent("This agent keeps no journal");
  });

  it("an admin's setting not read yet, an address naming a further chat: the door waits for the list (no today's view first)", async () => {
    let settingAnswer: (v: unknown) => void = () => {};
    vi.spyOn(api.settings, "get").mockImplementation((key: string) =>
      key === "chat.view" ? (new Promise((r) => { settingAnswer = r; }) as never) : (Promise.resolve({ key, value: null }) as never),
    );
    let listAnswer: (v: unknown) => void = () => {};
    vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => new Promise((r) => { listAnswer = r; }) as never);
    nav.searchParamsString = "agent=agent-2&chat=c-9";
    renderPage();
    expect(await screen.findByTestId("door-wait")).toBeInTheDocument();
    expect(screen.queryByText("Chat: Nova")).toBeNull();
    listAnswer({ chats: [rec({ core: true })], enabled: true, coreOn: true });
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=c-9"]));
    settingAnswer({ key: "chat.view", value: { preview: true } });
  });

  it("preview on, today's view picked: today's chat, made as before", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-8" } as never);
    renderPage();
    await user.click(within(await screen.findByTestId("draft-view-choice")).getByRole("radio", { name: "Today's view" }));
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2&chat=chat-8"]));
    expect(create.mock.calls).toEqual([["agent-2"]]);
    expect(record.sendToChat).toHaveBeenCalledWith("agent-2", "chat-8", "Sag PONG");
    expect(core.send).not.toHaveBeenCalled();
  });

  it("preview on but the core is not on (coreOn false): no choice, today's chat", async () => {
    preview = { preview: true };
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [], enabled: true, coreOn: false });
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7" } as never);
    renderPage();
    await screen.findByTestId("agent-chip-button");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2&chat=chat-7"]));
    expect(screen.queryByTestId("draft-view-choice")).toBeNull();
    expect(create.mock.calls).toEqual([["agent-2"]]);
  });

  it("the core switched off between the look and the send: the text comes back and a line above the field says why", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    vi.spyOn(api.chatRecord, "createChat").mockRejectedValue(new Error('API 409: {"detail":{"reason":"core_is_not_on"}}'));
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1));
    expect(screen.getByTestId("draft-refusal")).toHaveTextContent("The new chat view is switched off on the server — your message is back in the input.");
    expect(latestToast()).toBeNull();
    expect(nav.replaced).toEqual([]);
    expect(core.send).not.toHaveBeenCalled();
  });

  it.each([
    ["no_journal", 409, "This agent keeps no journal, so its chat can't begin in the new view. Choose Today's view — your message is back in the input."],
    ["agent_unreachable", 503, "The agent didn't answer, so the chat couldn't begin. Try again in a moment — your message is back in the input."],
  ])("the core refuses to begin it (%s): the text comes back and a line above the field says why in words", async (reason, status, words) => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    vi.spyOn(api.chatRecord, "createChat").mockRejectedValue(new Error(`API ${status}: {"detail":{"reason":"${reason}"}}`));
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1));
    expect(screen.getByTestId("draft-refusal")).toHaveTextContent(words);
    expect(latestToast()).toBeNull();
    expect(nav.replaced).toEqual([]);
  });

  it("the first line refused by the core: text back, and the retry reuses the chat made", async () => {
    preview = { preview: true };
    nav.searchParamsString = "new=1";
    const user = userEvent.setup();
    const create = vi.spyOn(api.chatRecord, "createChat").mockResolvedValue({ id: "chat-7", core: true } as never);
    core.send.mockRejectedValueOnce(new Error("refused: 503 agent_unreachable"));
    renderPage();
    await screen.findByTestId("draft-view-choice");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(record.draftRejected).toBe(1));
    expect(screen.getByTestId("draft-refusal")).toHaveTextContent("The agent didn't answer, so the chat couldn't begin. Try again in a moment — your message is back in the input.");
    await user.click(screen.getByRole("button", { name: "Draft Send" }));
    await waitFor(() => expect(screen.queryByTestId("draft-refusal")).toBeNull());
    await waitFor(() => expect(nav.replaced).toEqual(["/chat?id=chat-7"]));
    expect(create).toHaveBeenCalledTimes(1);
  });
});

// ── Heads in Chats (heads-sichtbar PR 2) ────────────────────────────────────

describe("SessionsPage — heads deep link (?head=)", () => {
  beforeEach(() => {
    nav.searchParamsString = "";
    nav.replaced = [];
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  });

  afterEach(() => vi.restoreAllMocks());

  it("opens the named run even when it is outside the recent-runs window (the one-off fallback fetch)", async () => {
    vi.spyOn(api.heads, "occupancy").mockResolvedValue({ boxes: {} });
    vi.spyOn(api.heads, "list").mockResolvedValue({ runs: [], archived_count: 1 });
    vi.spyOn(api.heads, "get").mockResolvedValue({
      run_id: "archived-1", task_id: null, title: "Old fixed head", harness: "omp", runtime_slug: "x",
      model: "glm", repo_full_name: null, branch: "b", mode: "fresh", restarted_from: null, box_keys: [],
      created_at: "2026-09-01T00:00:00Z", started_at: null, exited_at: "2026-09-02T00:00:00Z",
      state: "passed", reason: null, silent_s: null, heartbeat_stale: false, step: null, question: null,
      pr_url: null, tmux: null, run_record: false, task_deleted: false,
    });

    nav.searchParamsString = "head=archived-1";
    renderPage();
    await waitFor(() => expect(screen.getByTestId("chat-view-head")).toHaveTextContent("archived-1"));
    expect(api.heads.get).toHaveBeenCalledWith("archived-1");
  });

  it("selecting a head from the sidebar's Heads section opens it without a fallback fetch (already in the recent list)", async () => {
    vi.spyOn(api.heads, "occupancy").mockResolvedValue({ boxes: {} });
    vi.spyOn(api.heads, "list").mockResolvedValue({
      runs: [{
        run_id: "run-1", task_id: null, title: "Fix flaky retry test", harness: "omp", runtime_slug: "x",
        model: "glm", repo_full_name: null, branch: "b", mode: "fresh", restarted_from: null, box_keys: [],
        created_at: "2026-10-04T09:00:00Z", started_at: "2026-10-04T09:00:00Z", exited_at: null,
        state: "running", reason: null, silent_s: 5, heartbeat_stale: false, step: null, question: null,
        pr_url: null, tmux: null, run_record: false, task_deleted: false,
      }],
      archived_count: 0,
    });
    const getSpy = vi.spyOn(api.heads, "get");

    const user = userEvent.setup();
    renderPage();
    // Mobile list AND desktop rail are both mounted in jsdom regardless of
    // viewport (same reason `findOptionRow` exists above) — the mobile
    // list's own row is the one guaranteed clickable one.
    const row = (await within(screen.getByTestId("session-list-mobile")).findAllByTestId("head-chat-row"))[0];
    await user.click(row);
    await waitFor(() => expect(screen.getByTestId("chat-view-head")).toHaveTextContent("run-1"));
    expect(getSpy).not.toHaveBeenCalled();
  });

  // Review finding on PR #756: `selectedHeadId` is set before `selectedHeadRun`
  // resolves in this exact gap — `ChatView` (stubbed above) used to mount
  // with `head={null}` here, which the REAL component's "pick a session"
  // empty state (no header, no back chevron — see `ChatView.head.test.tsx`'s
  // own hooks-order regression test for the crash this caused) covered up in
  // THIS file because `ChatView` is a stub. `HeadChatPlaceholder` is not
  // mocked, so these two assert against the real component.
  it("while the fallback fetch for an off-window run is in flight, shows the loading placeholder with a back chevron — never the chat stub with head=null", async () => {
    vi.spyOn(api.heads, "occupancy").mockResolvedValue({ boxes: {} });
    vi.spyOn(api.heads, "list").mockResolvedValue({ runs: [], archived_count: 1 });
    let resolveGet!: (run: HeadRun) => void;
    vi.spyOn(api.heads, "get").mockReturnValue(new Promise<HeadRun>((resolve) => { resolveGet = resolve; }));

    nav.searchParamsString = "head=archived-1";
    renderPage();

    await waitFor(() => expect(screen.getByTestId("head-chat-placeholder")).toHaveAttribute("data-variant", "loading"));
    expect(screen.getByTestId("head-chat-back")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-view-stub")).not.toBeInTheDocument();

    resolveGet({
      run_id: "archived-1", task_id: null, title: "Old fixed head", harness: "omp", runtime_slug: "x",
      model: "glm", repo_full_name: null, branch: "b", mode: "fresh", restarted_from: null, box_keys: [],
      created_at: "2026-09-01T00:00:00Z", started_at: null, exited_at: "2026-09-02T00:00:00Z",
      state: "passed", reason: null, silent_s: null, heartbeat_stale: false, step: null, question: null,
      pr_url: null, tmux: null, run_record: false, task_deleted: false,
    });
    await waitFor(() => expect(screen.getByTestId("chat-view-head")).toHaveTextContent("archived-1"));
  });

  it("a `?head=` id that no longer exists (deleted/cleaned up) shows the not-found placeholder with a back chevron, never the chromeless agent empty-state", async () => {
    vi.spyOn(api.heads, "occupancy").mockResolvedValue({ boxes: {} });
    vi.spyOn(api.heads, "list").mockResolvedValue({ runs: [], archived_count: 0 });
    vi.spyOn(api.heads, "get").mockRejectedValue(new Error("API 404: run_not_found"));

    nav.searchParamsString = "head=gone-1";
    renderPage();

    await waitFor(() => expect(screen.getByTestId("head-chat-placeholder")).toHaveAttribute("data-variant", "not_found"));
    expect(screen.getByTestId("head-chat-not-found")).toBeInTheDocument();
    expect(screen.getByTestId("head-chat-back")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-view-stub")).not.toBeInTheDocument();
  });

  it("tapping an Archive-sheet row (archived run, never in the recent list) opens it through the same resolving → chat path", async () => {
    vi.spyOn(api.heads, "occupancy").mockResolvedValue({ boxes: {} });
    const ARCHIVED_ROW: HeadRun = {
      run_id: "archived-row-1", task_id: null, title: "Rotate the API key", harness: "claude", runtime_slug: "x",
      model: "claude-opus", repo_full_name: null, branch: "b", mode: "fresh", restarted_from: null, box_keys: [],
      created_at: "2026-09-01T00:00:00Z", started_at: null, exited_at: "2026-09-02T00:00:00Z",
      state: "passed", reason: null, silent_s: null, heartbeat_stale: false, step: null, question: null,
      pr_url: null, tmux: null, run_record: false, task_deleted: false,
    };
    vi.spyOn(api.heads, "list").mockImplementation(async (opts) =>
      opts?.archived ? { runs: [ARCHIVED_ROW] } : { runs: [], archived_count: 1 },
    );
    let resolveGet!: (run: HeadRun) => void;
    vi.spyOn(api.heads, "get").mockReturnValue(new Promise<HeadRun>((resolve) => { resolveGet = resolve; }));

    const user = userEvent.setup();
    renderPage();
    // Mobile list AND desktop rail both mount in jsdom regardless of
    // viewport — same reasoning as the recent-list click test above.
    const mobileList = await screen.findByTestId("session-list-mobile");
    await user.click(await within(mobileList).findByTestId("heads-archive-button"));
    const row = await within(await screen.findByTestId("head-archive-sheet")).findByTestId("head-chat-row");
    await user.click(row);

    // Sheet closes, placeholder shows while `api.heads.get` (the row's run
    // is not in the recent list) is still in flight.
    await waitFor(() => expect(screen.queryByTestId("head-archive-sheet")).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId("head-chat-placeholder")).toHaveAttribute("data-variant", "loading"));
    expect(api.heads.get).toHaveBeenCalledWith("archived-row-1");

    resolveGet(ARCHIVED_ROW);
    await waitFor(() => expect(screen.getByTestId("chat-view-head")).toHaveTextContent("archived-row-1"));
  });
});

// ── Phone history: back from a chat lands on the chats list ─────────────────
// The edge swipe is the browser's back, so on the phone the list must be the
// history entry directly behind every open chat (lib/chatHistory.ts). These
// tests pin the router calls; the history itself is proven in a real browser
// (playwright/chat-back.spec.ts) — a mocked router cannot show what back does.

describe("SessionsPage — phone history puts the list behind every chat", () => {
  const list = () => screen.getByTestId("session-list-mobile");
  const chat = () => screen.getByTestId("chat-column");
  const isHidden = (el: HTMLElement) => el.className.split(/\s+/).includes("hidden");
  let phone = true;

  beforeEach(() => {
    phone = true;
    useChatDrawerStore.getState().reset();
    nav.searchParamsString = "";
    nav.replaced = [];
    nav.pushed = [];
    nav.backs = 0;
    installLocalStorageShim();
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      value: (query: string) => ({ matches: phone && query.includes("max-width"), media: query }),
    });
    vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([
      mkAgent({ id: "agent-1", name: "Agent One" }),
      mkAgent({ id: "agent-2", name: "Agent Two" }),
    ]);
    vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
    // The record answers (no chat of the core): further-chat links open as today.
    vi.spyOn(api.chatRecord, "listChats").mockResolvedValue({ chats: [], enabled: true });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    delete (window as { matchMedia?: unknown }).matchMedia;
  });

  // The mocked router does not re-render on its own; Next does.
  const rerenderWith = (view: ReturnType<typeof renderPage>) =>
    view.rerender(
      <QueryClientProvider client={view.qc}>
        <SessionsPage />
      </QueryClientProvider>,
    );
  // A step through history (back/forward, Safari's edge swipe, the
  // chevron's router.back): the browser fires popstate, then Next reports
  // the URL it stepped to.
  const historyStepTo = (view: ReturnType<typeof renderPage>, search: string) => {
    nav.searchParamsString = search;
    window.dispatchEvent(new PopStateEvent("popstate"));
    rerenderWith(view);
  };

  it("a link from elsewhere (enter=1) turns its one entry into list + chat", async () => {
    nav.searchParamsString = "agent=agent-2&enter=1";
    const view = renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions"]));
    // Whether the push already happened depends on render timing (shell
    // review A6: flaky in a full run) — what matters is that nothing but the
    // chat is ever pushed.
    expect(nav.pushed.filter((u) => u !== "/sessions?agent=agent-2")).toEqual([]);
    // The chat stays on screen while the list entry goes in underneath.
    expect(isHidden(chat())).toBe(false);

    rerenderWith(view); // Next now reports the list URL
    await waitFor(() => expect(nav.pushed).toEqual(["/sessions?agent=agent-2"]));
    expect(isHidden(chat())).toBe(false);

    rerenderWith(view); // … and then the chat's own URL
    expect(nav.replaced).toEqual(["/sessions"]);
    expect(nav.pushed).toEqual(["/sessions?agent=agent-2"]);
    expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument();
  });

  it("a chat the browser returns to (no marker) is left alone — no doubled list", async () => {
    nav.searchParamsString = "agent=agent-2";
    renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(nav.replaced).toEqual([]);
    expect(nav.pushed).toEqual([]);
  });

  it("a link arriving while the list is open only drops the marker (the list is already behind)", async () => {
    const view = renderPage();
    await screen.findAllByText("Agent One");
    nav.searchParamsString = "agent=agent-2&enter=1";
    rerenderWith(view);
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(nav.replaced).toEqual(["/sessions?agent=agent-2"]);
    expect(nav.pushed).toEqual([]);
  });

  // Chats slice S2: a further chat of an agent is `?agent=…&chat=…`. Every
  // URL the page writes on the way keeps the chat — ChatView reads it there.
  it("a link to a further chat (enter=1) keeps ?chat= through list + chat", async () => {
    nav.searchParamsString = "agent=agent-2&enter=1&chat=c-2";
    const view = renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions"]));
    rerenderWith(view);
    await waitFor(() => expect(nav.pushed).toEqual(["/sessions?agent=agent-2&chat=c-2"]));
    rerenderWith(view);
    expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument();
  });

  it("on the desktop a further-chat link only drops the marker, never the chat", async () => {
    phone = false;
    nav.searchParamsString = "agent=agent-2&enter=1&chat=c-2";
    renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2&chat=c-2"]));
    expect(nav.pushed).toEqual([]);
  });

  it("from the agent's own chat to its further chat: the link is handled, not skipped", async () => {
    phone = false;
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    nav.searchParamsString = "agent=agent-2&enter=1&chat=c-2";
    rerenderWith(view);
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2&chat=c-2"]));
  });

  it("a /new that became a new chat opens it on top of the chat it was typed in", async () => {
    const user = userEvent.setup();
    nav.searchParamsString = "agent=agent-2";
    renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    const view = screen.getByTestId("chat-view-stub");
    const spy = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    await user.click(within(view).getByRole("button", { name: "Stub Open Chat" }));
    expect(nav.pushed).toEqual(["/sessions?agent=agent-2&chat=chat-9"]);
    // The list's row for the new chat comes at once, not on the next poll.
    expect(spy).toHaveBeenCalledWith({ queryKey: ["chat-record", "chats"] });
  });

  it("a ?chat= the record does not have is dropped from the URL (replace, not push)", async () => {
    const user = userEvent.setup();
    nav.searchParamsString = "agent=agent-2&chat=chat-gone";
    renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    nav.replaced = [];
    nav.pushed = [];
    const view = screen.getByTestId("chat-view-stub");
    await user.click(within(view).getByRole("button", { name: "Stub Chat Missing" }));
    expect(nav.replaced).toEqual(["/sessions?agent=agent-2"]);
    expect(nav.pushed).toEqual([]);
  });

  it("opening a chat from the list pushes it on top of the list", async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(await within(list()).findByRole("option", { name: /Agent Two/ }));
    expect(nav.pushed).toEqual(["/sessions?agent=agent-2"]);
    expect(isHidden(chat())).toBe(false);
  });

  it("the header's back chevron goes back in history, like the swipe", async () => {
    const user = userEvent.setup();
    nav.searchParamsString = "agent=agent-2";
    renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    await user.click(screen.getByRole("button", { name: "Stub Back" }));
    expect(nav.backs).toBe(1);
    expect(nav.replaced).toEqual([]);
  });

  // Operator report 15.12.2026: the edge swipe (the browser's back) brought
  // back the old full-screen list. The list entry behind a chat is now the
  // chat drawer — the same one the header's sidebar icon opens — over the
  // chat, which stays on screen.
  it("when back takes the chat out of the URL, the chat drawer opens over the chat — not the old list", async () => {
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(useChatDrawerStore.getState().open).toBe(false);

    historyStepTo(view, ""); // the browser went back to the list entry
    await waitFor(() => expect(useChatDrawerStore.getState().open).toBe(true));
    expect(useChatDrawerStore.getState().returnTo).toBe("/sessions?agent=agent-2");
    expect(isHidden(list())).toBe(true);
    expect(isHidden(chat())).toBe(false);
  });

  it("back from a further chat remembers that chat (with ?chat=) for the way forward", async () => {
    nav.searchParamsString = "agent=agent-2&chat=c-2";
    const view = renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    historyStepTo(view, "");
    await waitFor(() => expect(useChatDrawerStore.getState().returnTo).toBe("/sessions?agent=agent-2&chat=c-2"));
  });

  it("a chat named in the URL again (pick, forward, drawer dismissed) closes the drawer that stood in for the list", async () => {
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    historyStepTo(view, "");
    await waitFor(() => expect(useChatDrawerStore.getState().open).toBe(true));

    nav.searchParamsString = "agent=agent-1";
    rerenderWith(view);
    await waitFor(() => expect(screen.getByText("Chat: Agent One")).toBeInTheDocument());
    expect(useChatDrawerStore.getState().open).toBe(false);
    expect(useChatDrawerStore.getState().returnTo).toBeNull();
  });

  // Operator report 17.12.2026 ("the side panel gets stuck half-way, you
  // can't create new chats"): "+ new chat" in the drawer, opened over a
  // chat, pushes `?new=1` — the URL loses the chat without any step back.
  // The drawer sprang open again over the draft (mid-exit), and dismissing
  // it went forward to the OLD chat. Only a history step is "back".
  it("'+ new chat' from a chat (a push, not back) opens the draft — the drawer stays shut", async () => {
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    useChatDrawerStore.getState().setOpen(true); // the sidebar icon
    useChatDrawerStore.getState().setOpen(false); // the "+" closes it (a pick) …
    nav.searchParamsString = "new=1"; // … and pushes ?new=1
    rerenderWith(view);
    await screen.findByTestId("chat-view-draft");
    // Give a wrongly-reopening effect its chance before asserting.
    await new Promise((r) => setTimeout(r, 20));
    expect(useChatDrawerStore.getState().open).toBe(false);
    expect(useChatDrawerStore.getState().returnTo).toBeNull();
    expect(isHidden(chat())).toBe(false);
  });

  it("'all chats' from a chat (a push) shows the full list, no drawer over it", async () => {
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    nav.searchParamsString = "all=1";
    rerenderWith(view);
    await screen.findByTestId("all-chats-title");
    await new Promise((r) => setTimeout(r, 20));
    expect(useChatDrawerStore.getState().open).toBe(false);
  });

  it("a history step consumed once: a later push without a chat does not open the drawer", async () => {
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    historyStepTo(view, "");
    await waitFor(() => expect(useChatDrawerStore.getState().open).toBe(true));
    // Dismiss: forward to the chat (a push), then the icon, then "+".
    const back = useChatDrawerStore.getState().dismiss();
    nav.searchParamsString = (back ?? "").split("?")[1] ?? "";
    rerenderWith(view);
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    useChatDrawerStore.getState().setOpen(true);
    useChatDrawerStore.getState().setOpen(false);
    nav.searchParamsString = "new=1";
    rerenderWith(view);
    await screen.findByTestId("chat-view-draft");
    await new Promise((r) => setTimeout(r, 20));
    expect(useChatDrawerStore.getState().open).toBe(false);
  });

  // Live order in Chrome (17.12.2026 run): Next's own popstate listener is
  // registered before the page's, and React renders the traversal
  // synchronously inside it — the page's effect sees the list URL while the
  // popstate is still being dispatched, before the page's listener ran.
  it("back rendered synchronously inside the router's popstate listener still opens the drawer — and counts once", async () => {
    let view: ReturnType<typeof renderPage> | null = null;
    let target = "";
    const routerOnPop = () => {
      nav.searchParamsString = target;
      rerenderWith(view!);
    };
    window.addEventListener("popstate", routerOnPop); // before the page mounts, like Next
    try {
      nav.searchParamsString = "agent=agent-2";
      view = renderPage();
      await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
      target = "";
      window.dispatchEvent(new PopStateEvent("popstate"));
      await waitFor(() => expect(useChatDrawerStore.getState().open).toBe(true));
      expect(useChatDrawerStore.getState().returnTo).toBe("/sessions?agent=agent-2");
    } finally {
      window.removeEventListener("popstate", routerOnPop);
    }
    // Dismissed → forward to the chat (a push); then the icon and "+": the
    // same popstate must not count again as a step.
    const back = useChatDrawerStore.getState().dismiss();
    nav.searchParamsString = (back ?? "").split("?")[1] ?? "";
    rerenderWith(view!);
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    useChatDrawerStore.getState().setOpen(true);
    useChatDrawerStore.getState().setOpen(false);
    nav.searchParamsString = "new=1";
    rerenderWith(view!);
    await screen.findByTestId("chat-view-draft");
    await new Promise((r) => setTimeout(r, 20));
    expect(useChatDrawerStore.getState().open).toBe(false);
  });

  it("forward into a chat rendered inside the router's popstate leaves no stale step: '+' then opens the draft, no drawer", async () => {
    let view: ReturnType<typeof renderPage> | null = null;
    const routerOnPop = () => {
      nav.searchParamsString = "agent=agent-2";
      rerenderWith(view!);
    };
    window.addEventListener("popstate", routerOnPop);
    try {
      view = renderPage();
      await screen.findAllByText("Agent One");
      window.dispatchEvent(new PopStateEvent("popstate")); // forward to the chat
      await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    } finally {
      window.removeEventListener("popstate", routerOnPop);
    }
    nav.searchParamsString = "new=1"; // the drawer's "+": a push
    rerenderWith(view!);
    await screen.findByTestId("chat-view-draft");
    await new Promise((r) => setTimeout(r, 20));
    expect(useChatDrawerStore.getState().open).toBe(false);
  });

  it("on the desktop back still shows the list (no drawer there)", async () => {
    phone = false;
    nav.searchParamsString = "agent=agent-2";
    const view = renderPage();
    await waitFor(() => expect(screen.getByText("Chat: Agent Two")).toBeInTheDocument());
    historyStepTo(view, "");
    await waitFor(() => expect(isHidden(list())).toBe(false));
    expect(useChatDrawerStore.getState().open).toBe(false);
  });

  // Live voice (live finding 13.10.2026): back on the list the last chat
  // stays mounted, just hidden. A running call must float there, so the
  // hidden chat must not claim it. (The list screen is still reached by the
  // header chevron of a chat the URL does not name.)
  it("the chat hidden behind the phone list is not 'on screen' for the live voice", async () => {
    const user = userEvent.setup();
    renderPage();
    await waitFor(() => expect(isHidden(chat())).toBe(false));
    expect(screen.getByTestId("chat-view-stub")).toHaveAttribute("data-voice-on-screen", "true");

    await user.click(screen.getByRole("button", { name: "Stub Back" }));
    await waitFor(() => expect(isHidden(list())).toBe(false));
    expect(isHidden(chat())).toBe(true);
    expect(screen.getByTestId("chat-view-stub")).toHaveAttribute("data-voice-on-screen", "false");
  });

  it("on the desktop the chat column is always on screen for the live voice", async () => {
    phone = false;
    nav.searchParamsString = "agent=agent-2";
    renderPage();
    await screen.findByText("Chat: Agent Two");
    expect(screen.getByTestId("chat-view-stub")).toHaveAttribute("data-voice-on-screen", "true");
  });

  it("desktop keeps one entry per link: the marker goes, nothing is pushed", async () => {
    phone = false;
    nav.searchParamsString = "agent=agent-2&enter=1";
    renderPage();
    await waitFor(() => expect(nav.replaced).toEqual(["/sessions?agent=agent-2"]));
    expect(nav.pushed).toEqual([]);
  });

  it("desktop: picking a chat from the list adds no history entry", async () => {
    phone = false;
    const user = userEvent.setup();
    renderPage();
    await screen.findAllByText("Agent One");
    await user.click(within(screen.getByTestId("session-list-mobile")).getByRole("option", { name: /Agent Two/ }));
    expect(nav.pushed).toEqual([]);
  });
});
