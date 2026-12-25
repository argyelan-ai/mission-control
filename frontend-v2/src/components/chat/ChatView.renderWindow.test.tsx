/**
 * ChatView — the chunked first paint mounts a screenful before the whole
 * transcript. The old __perf__ bench compared two render durations and went red
 * whenever the machine stalled; this asserts what the window actually changes.
 */
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from "vitest";
import { act, render } from "@testing-library/react";
import { ChatView, INITIAL_RENDER_WINDOW } from "./ChatView";
import { useChatStream, type UseChatStreamResult } from "@/hooks/useChatStream";
import type { AgentWithState } from "./TerminalPanel";
import type { MessageEvent } from "@/lib/chatTypes";

vi.mock("@/hooks/useChatStream", () => ({ useChatStream: vi.fn() }));
vi.mock("./useRecordChat", async () => {
  const actual = await vi.importActual<typeof import("./useRecordChat")>("./useRecordChat");
  return { ...actual, useRecordChat: vi.fn(() => ({ disabled: true })), sendToChat: vi.fn() };
});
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
      answerElicitation: vi.fn().mockResolvedValue({ status: "answered" }),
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

beforeAll(() => {
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
  class MockResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  window.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;
});


const mockChatStream = vi.mocked(useChatStream);

const AGENT = {
  id: "agent-1",
  name: "Cody",
  status: "idle",
  agent_runtime: "cli-bridge",
  headless_chat: true,
  tasks_in_own_session: false,
  model: null,
} as unknown as AgentWithState;

const TOTAL = 200;

function history(count: number): MessageEvent[] {
  return Array.from({ length: count }, (_, i) => ({
    kind: "message" as const,
    uuid: `m${i}`,
    ts: "2026-11-19T10:00:00Z",
    role: i % 2 === 0 ? ("assistant" as const) : ("user" as const),
    text: `turn-${i}-end`,
    model: null,
    sidechain: false,
  }));
}

function mountedTurns(container: HTMLElement): number {
  return (container.textContent ?? "").match(/turn-\d+-end/g)?.length ?? 0;
}

/**
 * The chunked first paint (ChatView's INITIAL_RENDER_WINDOW): the first commit
 * mounts only the tail of a long transcript, the rest joins one animation frame
 * later. What it protects is the NUMBER of items in the first commit, so that is
 * what is asserted — a count, never a duration (a duration comparison turns red
 * whenever the machine stalls, and says nothing about the window).
 */
describe("chunked first paint", () => {
  let frames: FrameRequestCallback[];

  beforeEach(() => {
    frames = [];
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => frames.push(cb));
    vi.stubGlobal("cancelAnimationFrame", () => {});
    mockChatStream.mockReturnValue({
      events: history(TOTAL),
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
    } as unknown as UseChatStreamResult);
  });

  afterEach(() => vi.unstubAllGlobals());

  it("mounts only the last INITIAL_RENDER_WINDOW items first, and all of them one frame later", () => {
    const { container } = render(
      <ChatView
        agent={AGENT}
        hasTranscript
        detailLevel="normal"
        onDetailLevelChange={() => {}}
        centerView="chat"
        onCenterViewChange={() => {}}
      />,
    );

    expect(mountedTurns(container)).toBe(INITIAL_RENDER_WINDOW);
    expect(container.textContent).toContain(`turn-${TOTAL - 1}-end`);
    expect(container.textContent).not.toContain("turn-0-end");

    act(() => frames.splice(0).forEach((cb) => cb(0)));

    expect(mountedTurns(container)).toBe(TOTAL);
    expect(container.textContent).toContain("turn-0-end");
  });
});
