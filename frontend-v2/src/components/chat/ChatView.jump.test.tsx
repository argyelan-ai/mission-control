/**
 * ChatView — jump to a search hit (`&msg=<eventId>&msgChat=…&msgSession=…`,
 * messageJump.ts): the matched message scrolls into view and is marked for
 * a moment — on a fresh mount and when the chat is already open. A hit
 * before what the chat shows (an earlier session) opens that part of the
 * chat read only; a hit that cannot be found says so, quietly.
 */
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import en from "../../../messages/en.json";
import { ChatView } from "./ChatView";
import { useChatStream, type UseChatStreamResult } from "@/hooks/useChatStream";
import { api } from "@/lib/api";
import type { AgentWithState } from "./TerminalPanel";
import type { MessageEvent } from "@/lib/chatTypes";
import type { RecordChat } from "@/lib/api";
import { useRecordChat, type RecordChatResult } from "./useRecordChat";
import { findRecordMessage } from "./messageJump";
import { notify } from "@/lib/notify";

vi.mock("@/hooks/useChatStream", () => ({ useChatStream: vi.fn() }));
vi.mock("./useRecordChat", async () => {
  const actual = await vi.importActual<typeof import("./useRecordChat")>("./useRecordChat");
  return { ...actual, useRecordChat: vi.fn(), sendToChat: vi.fn() };
});
vi.mock("./messageJump", async () => {
  const actual = await vi.importActual<typeof import("./messageJump")>("./messageJump");
  return { ...actual, findRecordMessage: vi.fn() };
});
vi.mock("@/lib/notify", () => ({ notify: { info: vi.fn(), error: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("@/hooks/useChatTasks", () => ({ useChatTasks: vi.fn(() => ({ data: null, settled: false, error: false })) }));
vi.mock("@/hooks/useTaskSteps", () => ({ useTaskSteps: vi.fn(() => new Map()) }));
vi.mock("@/hooks/useEngineActivity", () => ({ useEngineBusy: vi.fn(() => false) }));
vi.mock("@/hooks/useCommsDirectory", () => ({ useCommsDirectory: vi.fn(() => ({ data: undefined, isError: false })) }));
vi.mock("@/hooks/useHeadTranscript", () => ({
  useHeadTranscript: vi.fn(() => ({
    events: [], subagentRuns: [], state: null, usage: null, session: null, hasMore: false,
    connected: false, loading: false, error: null, capabilities: null, pendingEchoes: [],
    echoSent: vi.fn(), echoFailed: vi.fn(), echoAgentStarting: vi.fn(), withdrawQueued: vi.fn(() => []),
    awaitingResponse: false, preview: null,
  })),
  useHeadTranscriptMeta: vi.fn(() => ({ source: null, reader: null, reason: null })),
}));
vi.mock("@/lib/api", () => ({
  api: {
    chat: {
      sendText: vi.fn().mockResolvedValue(undefined),
      sendKeys: vi.fn().mockResolvedValue(undefined),
      setEffort: vi.fn().mockResolvedValue(undefined),
      clearQueue: vi.fn().mockResolvedValue({ dropped: [] }),
    },
  },
}));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => true }));
const navMock = vi.hoisted(() => ({ params: new URLSearchParams() }));
vi.mock("next/navigation", () => ({ useSearchParams: () => navMock.params }));
vi.mock("@/components/layout/BackToOverview", () => ({ BackToOverview: () => null }));
vi.mock("@/components/voice/VoiceWidget", () => ({ VoiceButton: () => null }));
// The live voice dock wraps only the agent's own composer — marked, so a
// test can see which of the two composers stands.
vi.mock("@/components/voice/live/VoiceLive", () => ({
  VoiceLiveDock: ({ children }: { children: (slot: null) => React.ReactNode }) => (
    <div data-testid="voice-dock">{children(null)}</div>
  ),
}));
vi.mock("./ChatChangesInline", () => ({ ChatChangesInline: () => null }));
vi.mock("./TerminalPanel", async () => {
  const actual = await vi.importActual<typeof import("./TerminalPanel")>("./TerminalPanel");
  return { ...actual, TerminalPanel: () => <div data-testid="terminal-panel-stub" /> };
});

const scrollIntoView = vi.fn();
beforeAll(() => {
  window.HTMLElement.prototype.scrollIntoView = scrollIntoView;
  class MockResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  window.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;
});

const mockChatStream = vi.mocked(useChatStream);
const mockRecord = vi.mocked(useRecordChat);
const mockFind = vi.mocked(findRecordMessage);

const AGENT = {
  id: "agent-1",
  name: "Cody",
  status: "idle",
  agent_runtime: "cli-bridge",
  headless_chat: true,
  tasks_in_own_session: false,
  model: null,
} as unknown as AgentWithState;

function msg(uuid: string, role: MessageEvent["role"], text: string): MessageEvent {
  return { kind: "message", uuid, ts: "2026-11-19T10:00:00Z", role, text, model: null, sidechain: false };
}

function mkStream(overrides: Partial<UseChatStreamResult> = {}): UseChatStreamResult {
  return {
    events: [],
    toolOutputs: {},
    elicitationResults: {},
    mode: null,
    subagentRuns: [],
    state: { kind: "state", status: "idle", prompt: null },
    usage: null,
    session: { sessionId: "s1", live: true, startedAt: "2026-11-19T09:00:00Z" },
    hasMore: false,
    connected: true,
    loading: false,
    error: null,
    capabilities: null,
    pendingEchoes: [],
    echoSent: vi.fn(),
    echoFailed: vi.fn(),
    echoAgentStarting: vi.fn(),
    awaitingResponse: false,
    preview: null,
    todos: null,
    withdrawQueued: vi.fn(() => []),
    ...overrides,
  };
}

const CHATS: RecordChat[] = [
  {
    id: "chat-own", title: "Cody", harness: "omp", model: null, legacyAgentId: "agent-1", agentDefault: true,
    nativeSessionId: null, pinned: false, archived: false, lastActivityAt: null, createdAt: "2026-11-01T00:00:00Z",
  },
  {
    id: "chat-2", title: "Cody", harness: "omp", model: null, legacyAgentId: "agent-1", agentDefault: false,
    nativeSessionId: null, pinned: false, archived: false, lastActivityAt: null, createdAt: "2026-11-19T08:00:00Z",
  },
];

function mkRecord(overrides: Partial<RecordChatResult> = {}): RecordChatResult {
  return {
    ...mkStream({ session: null }),
    events: [msg("r1", "user", "only in chat two"), msg("r2", "assistant", "answer in chat two")],
    disabled: false,
    missing: false,
    recordChats: CHATS,
    chatModel: null,
    ...overrides,
  };
}

function renderView(props: Partial<React.ComponentProps<typeof ChatView>> = {}) {
  return render(
    <ChatView
      agent={AGENT}
      hasTranscript
      detailLevel="normal"
      onDetailLevelChange={() => {}}
      centerView="chat"
      onCenterViewChange={() => {}}
      {...props}
    />,
  );
}


const HIT = "agent=agent-1&from=link&msg=ev-9&msgChat=chat-own&msgSession=sess-1";

beforeEach(() => {
  vi.clearAllMocks();
  navMock.params = new URLSearchParams("agent=agent-1");
  mockChatStream.mockReturnValue(
    mkStream({ events: [msg("a0", "user", "hello"), msg("a1", "assistant", "the Kühlstand is fine"), msg("a2", "assistant", "latest")] }), // lang-de-ok
  );
  mockRecord.mockReturnValue(mkRecord());
});

function row(uuid: string): HTMLElement | null {
  return document.querySelector(`[data-msg-uuid="${uuid}"]`);
}

describe("ChatView — jump to a search hit", () => {
  it("scrolls the hit into view and marks it when the URL names it", async () => {
    mockFind.mockResolvedValue({ uuid: "a1", sessionId: "sess-1" });
    navMock.params = new URLSearchParams(HIT);
    const onJumpDone = vi.fn();
    renderView({ onJumpDone });
    await waitFor(() => expect(onJumpDone).toHaveBeenCalledTimes(1));
    expect(mockFind).toHaveBeenCalledWith("chat-own", "ev-9", "sess-1");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView.mock.contexts[0]).toBe(row("a1"));
    expect(row("a1")).toHaveAttribute("data-jump-flash", "true");
    expect(row("a2")).not.toHaveAttribute("data-jump-flash");
  });

  it("also jumps when that chat is already open (no remount)", async () => {
    mockFind.mockResolvedValue({ uuid: "a1", sessionId: "sess-1" });
    const onJumpDone = vi.fn();
    const view = renderView({ onJumpDone });
    expect(scrollIntoView).not.toHaveBeenCalled();
    navMock.params = new URLSearchParams(HIT);
    view.rerender(
      <ChatView agent={AGENT} hasTranscript detailLevel="normal" onDetailLevelChange={() => {}} centerView="chat" onCenterViewChange={() => {}} onJumpDone={onJumpDone} />,
    );
    await waitFor(() => expect(onJumpDone).toHaveBeenCalledTimes(1));
    expect(scrollIntoView.mock.contexts[0]).toBe(row("a1"));
    expect(row("a1")).toHaveAttribute("data-jump-flash", "true");
  });

  it("the mark goes after 1.5 s", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      mockFind.mockResolvedValue({ uuid: "a1", sessionId: "sess-1" });
      navMock.params = new URLSearchParams(HIT);
      renderView({ onJumpDone: vi.fn() });
      await waitFor(() => expect(row("a1")).toHaveAttribute("data-jump-flash", "true"));
      await act(async () => {
        vi.advanceTimersByTime(1_600);
      });
      expect(row("a1")).not.toHaveAttribute("data-jump-flash");
    } finally {
      vi.useRealTimers();
    }
  });

  it("a hit in an earlier session opens that session read only, at the hit", async () => {
    mockFind.mockResolvedValue({ uuid: "old-7", sessionId: "sess-old" });
    mockRecord.mockImplementation(((chatId: string | null, _active?: boolean, opts?: { sessionId?: string | null }) =>
      opts?.sessionId === "sess-old" && chatId === "chat-own"
        ? mkRecord({ events: [msg("old-6", "user", "earlier question"), msg("old-7", "assistant", "cooling stand answer")] })
        : mkRecord()) as typeof useRecordChat);
    navMock.params = new URLSearchParams("agent=agent-1&from=link&msg=ev-old&msgChat=chat-own&msgSession=sess-old");
    const onJumpDone = vi.fn();
    renderView({ onJumpDone });
    await waitFor(() => expect(onJumpDone).toHaveBeenCalledTimes(1));
    expect(mockRecord).toHaveBeenCalledWith("chat-own", false, { sessionId: "sess-old", around: "ev-old" });
    expect(screen.getByText("cooling stand answer")).toBeInTheDocument();
    expect(scrollIntoView.mock.contexts[0]).toBe(row("old-7"));
    expect(row("old-7")).toHaveAttribute("data-jump-flash", "true");
    // read only: the earlier bar instead of the composer
    expect(screen.getByTestId("chat-earlier-bar")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(notify.info).not.toHaveBeenCalled();
    // and back to the chat as it is now
    fireEvent.click(screen.getByRole("button", { name: en.sessions.jumpBackToLatest }));
    expect(screen.queryByTestId("chat-earlier-bar")).toBeNull();
    expect(screen.getByText("latest")).toBeInTheDocument();
  });

  it("not found in the record → a quiet notice, the chat stays as it is", async () => {
    mockFind.mockResolvedValue(null);
    navMock.params = new URLSearchParams(HIT);
    const onJumpDone = vi.fn();
    renderView({ onJumpDone });
    await waitFor(() => expect(onJumpDone).toHaveBeenCalledTimes(1));
    expect(notify.info).toHaveBeenCalledWith(en.sessions.jumpNotReachable);
    expect(scrollIntoView).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toBeInTheDocument();
  });

  it("found in the record but on screen nowhere, even in its session → the notice", async () => {
    mockFind.mockResolvedValue({ uuid: "gone", sessionId: "sess-old" });
    navMock.params = new URLSearchParams(HIT);
    const onJumpDone = vi.fn();
    renderView({ onJumpDone });
    await waitFor(() => expect(onJumpDone).toHaveBeenCalledTimes(1));
    expect(notify.info).toHaveBeenCalledWith(en.sessions.jumpNotReachable);
    expect(screen.queryByTestId("chat-earlier-bar")).toBeNull();
  });
});
