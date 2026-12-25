/**
 * ChatView — a further chat of an agent (chats slice S2): `?chat=<id>` reads
 * the chat record and sends with `chatId`; `/new` that came back as a new
 * chat (201 `newChat`) opens it; without the record flag (404) or without
 * `?chat=` the agent's own chat is exactly as before.
 *
 * `useChatStream` and `useRecordChat` are both mocked — their own wiring is
 * covered by useChatStream.test.ts and useRecordChat.test.tsx.
 */
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChatView } from "./ChatView";
import { useChatStream, type UseChatStreamResult } from "@/hooks/useChatStream";
import { api } from "@/lib/api";
import type { AgentWithState } from "./TerminalPanel";
import type { MessageEvent } from "@/lib/chatTypes";
import type { RecordChat } from "@/lib/api";
import { sendToChat, useRecordChat, type RecordChatResult } from "./useRecordChat";
import { useOpenChat } from "@/components/layout/useChatList";

vi.mock("@/hooks/useChatStream", () => ({ useChatStream: vi.fn() }));
vi.mock("./useRecordChat", async () => {
  const actual = await vi.importActual<typeof import("./useRecordChat")>("./useRecordChat");
  return { ...actual, useRecordChat: vi.fn(), sendToChat: vi.fn() };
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
const mockRecord = vi.mocked(useRecordChat);
const mockSendToChat = vi.mocked(sendToChat);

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

function OpenChatProbe() {
  return <span data-testid="open-chat">{useOpenChat() ?? "none"}</span>;
}

async function send(text: string) {
  const user = userEvent.setup();
  const box = screen.getByRole("textbox");
  await user.type(box, text);
  // "/new" is a listed command: the "/" menu opens, and Enter there would only
  // pick it. Escape closes the menu (text stays), the next Enter sends.
  if (screen.queryByTestId("slash-palette")) await user.keyboard("{Escape}");
  await user.keyboard("{Enter}");
}

beforeEach(() => {
  vi.clearAllMocks();
  navMock.params = new URLSearchParams();
  mockChatStream.mockReturnValue(mkStream({ events: [msg("a1", "assistant", "main chat answer")] }));
  mockRecord.mockReturnValue(mkRecord());
  mockSendToChat.mockResolvedValue(undefined);
});

describe("ChatView — further chat (?chat=)", () => {
  it("without ?chat= it is the agent's own chat, exactly as before", () => {
    renderView();
    expect(mockRecord).toHaveBeenCalledWith(null);
    expect(mockChatStream).toHaveBeenLastCalledWith("agent-1", true);
    expect(screen.getByText("main chat answer")).toBeInTheDocument();
    expect(screen.queryByText("answer in chat two")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-header-title")).toHaveTextContent("Cody");
    expect(screen.getByTestId("chat-header-title")).not.toHaveTextContent("chat 2");
    expect(screen.getByTestId("voice-dock")).toBeInTheDocument();
  });

  it("reads ?chat= : the record's history, its own header name, no live stream", () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    renderView();
    expect(mockRecord).toHaveBeenCalledWith("chat-2");
    // The agent stream is switched off — no second subscription for a chat
    // that is not on screen.
    expect(mockChatStream).toHaveBeenLastCalledWith("agent-1", false);
    expect(screen.getByText("answer in chat two")).toBeInTheDocument();
    expect(screen.queryByText("main chat answer")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-header-title")).toHaveTextContent("Cody · chat 2");
    // Live voice acts on the agent's own chat — not offered here.
    expect(screen.queryByTestId("voice-dock")).not.toBeInTheDocument();
  });

  it("ignores ?chat= of another agent (a desktop pick does not touch the URL)", () => {
    navMock.params = new URLSearchParams("agent=agent-9&chat=chat-2");
    renderView();
    expect(mockRecord).toHaveBeenCalledWith(null);
    expect(screen.getByText("main chat answer")).toBeInTheDocument();
  });

  it("record flag off (404): ?chat= shows the agent's own chat, unchanged", () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({ disabled: true, events: [] }));
    renderView();
    expect(mockChatStream).toHaveBeenLastCalledWith("agent-1", true);
    expect(screen.getByText("main chat answer")).toBeInTheDocument();
    expect(screen.getByTestId("chat-header-title")).not.toHaveTextContent("chat 2");
    expect(screen.getByTestId("voice-dock")).toBeInTheDocument();
  });

  it("chat not there (404 'Chat not found'): own chat shows and the page is asked to drop &chat=", () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-gone");
    mockRecord.mockReturnValue(mkRecord({ missing: true, events: [] }));
    const onChatMissing = vi.fn();
    renderView({ onChatMissing });
    expect(onChatMissing).toHaveBeenCalledTimes(1);
    expect(mockChatStream).toHaveBeenLastCalledWith("agent-1", true);
    expect(screen.getByText("main chat answer")).toBeInTheDocument();
    expect(screen.getByTestId("chat-header-title")).not.toHaveTextContent("chat 2");
  });

  it("a further chat that is there never asks to drop &chat=", () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    const onChatMissing = vi.fn();
    renderView({ onChatMissing });
    expect(onChatMissing).not.toHaveBeenCalled();
  });

  it("sends into the further chat with its chatId — never into the agent's own", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    const rec = mkRecord();
    mockRecord.mockReturnValue(rec);
    renderView();
    await send("hello two");
    await waitFor(() => expect(mockSendToChat).toHaveBeenCalledWith("agent-1", "chat-2", "hello two"));
    expect(api.chat.sendText).not.toHaveBeenCalled();
    expect(rec.echoSent).toHaveBeenCalledWith("hello two", false);
  });

  it("names the further chat's own model in the composer chip, read-only — never \"—\" (operator finding 29.11.2026)", () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({ chatModel: "mc-openai/GLM-5.3-Flash-EXL3" }));
    renderView();
    const chip = screen.getByTestId("model-chip-static");
    expect(chip).toHaveTextContent(/^GLM-5.3-Flash-EXL3$/);
    // No Claude alias list for a chat that reports no model list.
    expect(screen.queryByTestId("model-chip")).toBeNull();
  });

  it("a message sent while the further chat's turn runs goes in as mid-turn", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    const rec = mkRecord({ state: { kind: "state", status: "working", prompt: null } });
    mockRecord.mockReturnValue(rec);
    renderView();
    await send("also add foam");
    await waitFor(() => expect(mockSendToChat).toHaveBeenCalledWith("agent-1", "chat-2", "also add foam"));
    expect(rec.echoSent).toHaveBeenCalledWith("also add foam", true);
  });

  it("the agent's own chat still sends without a chatId", async () => {
    renderView();
    await send("hello main");
    await waitFor(() => expect(api.chat.sendText).toHaveBeenCalledWith("agent-1", "hello main"));
    expect(mockSendToChat).not.toHaveBeenCalled();
  });

  it("/new in the agent's own chat that became a new chat (201 newChat) opens it", async () => {
    const onOpenChat = vi.fn();
    vi.mocked(api.chat.sendText).mockResolvedValueOnce({ newChat: { id: "chat-3" } } as unknown as void);
    renderView({ onOpenChat });
    await send("/new");
    await waitFor(() => expect(onOpenChat).toHaveBeenCalledWith("chat-3"));
  });

  it("/new inside a further chat opens the next new chat too", async () => {
    const onOpenChat = vi.fn();
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockSendToChat.mockResolvedValueOnce({ newChat: { id: "chat-4" } });
    renderView({ onOpenChat });
    await send("/new");
    await waitFor(() => expect(onOpenChat).toHaveBeenCalledWith("chat-4"));
  });

  it("a plain reply (204) opens nothing", async () => {
    const onOpenChat = vi.fn();
    renderView({ onOpenChat });
    await send("just text");
    await waitFor(() => expect(api.chat.sendText).toHaveBeenCalled());
    await act(async () => {});
    expect(onOpenChat).not.toHaveBeenCalled();
  });

  it("tells the chat list which further chat is open — and forgets it on leave", () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    const { unmount } = render(<OpenChatProbe />);
    const view = renderView();
    expect(screen.getByTestId("open-chat")).toHaveTextContent("chat-2");
    view.unmount();
    expect(screen.getByTestId("open-chat")).toHaveTextContent("none");
    unmount();
  });

  it("the agent's own chat marks no further chat as open", () => {
    render(<OpenChatProbe />);
    renderView();
    expect(screen.getByTestId("open-chat")).toHaveTextContent("none");
  });
});

describe("ChatView — a new, empty further chat (New chat → pick)", () => {
  beforeEach(() => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({ events: [] }));
  });

  it("says it is a new chat with the agent — not the terminal hint of the agent's own chat", () => {
    renderView();
    const empty = screen.getByTestId("chat-empty-new");
    expect(empty).toHaveTextContent("New chat with Cody");
    expect(empty).toHaveTextContent("Write your first message below.");
    expect(empty).not.toHaveTextContent("terminal");
    expect(screen.queryByTestId("chat-empty")).not.toBeInTheDocument();
  });

  it("opens with the composer focused", async () => {
    renderView();
    await waitFor(() => expect(screen.getByRole("textbox")).toHaveFocus());
  });

  it("the agent's own empty chat keeps its old empty state and does not grab focus", () => {
    navMock.params = new URLSearchParams();
    mockChatStream.mockReturnValue(mkStream({ events: [] }));
    renderView();
    expect(screen.getByTestId("chat-empty")).toHaveTextContent("No messages yet");
    expect(screen.getByRole("textbox")).not.toHaveFocus();
  });

  it("the first message goes into the new chat (chatId), the agent's own chat gets nothing", async () => {
    renderView();
    await send("hi");
    await waitFor(() => expect(mockSendToChat).toHaveBeenCalledWith("agent-1", "chat-2", "hi"));
    expect(api.chat.sendText).not.toHaveBeenCalled();
  });
});

// Every control of a further chat acts on THAT chat (live 13.12.2026: the
// answer to a question card in a further chat went to the agent's default
// chat and came back "no longer open" while the turn waited on it).
describe("ChatView — the controls of a further chat name it", () => {
  const working = { kind: "state" as const, status: "working" as const, prompt: null };
  const queued = [{ id: "echo-1", text: "then also do X", sentAt: Date.now(), status: "queued" as const }];

  it("Stop takes back that chat's queue and cancels that chat's turn", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({ state: working, pendingEchoes: queued }));
    renderView();
    await userEvent.setup().click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Escape"], "chat-2"));
    expect(api.chat.clearQueue).toHaveBeenCalledWith("agent-1", "chat-2");
  });

  it("taking back or editing a queued message empties that chat's queue", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({ state: working, pendingEchoes: queued }));
    renderView();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Edit queued message" }));
    await waitFor(() => expect(api.chat.clearQueue).toHaveBeenCalledWith("agent-1", "chat-2"));
    await user.click(screen.getByRole("button", { name: "Take back queued message" }));
    await waitFor(() => expect(api.chat.clearQueue).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.chat.clearQueue).mock.calls.every((c) => c[1] === "chat-2")).toBe(true);
  });

  it("a question card in that chat is answered in that chat", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({
      events: [{
        kind: "elicitation", uuid: "el-card", ts: "2026-11-19T10:00:00Z", elicitationId: "el-0123456789ab",
        message: "Which database?",
        schema: { type: "object", properties: { value: { type: "string", enum: ["Postgres", "SQLite"] } }, required: ["value"] },
      }],
    }));
    renderView();
    // Shut for a second first: one tap answers it.
    await waitFor(() => expect(screen.getByRole("button", { name: "SQLite" })).not.toHaveAttribute("aria-disabled"), { timeout: 3000 });
    await userEvent.setup().click(screen.getByRole("button", { name: "SQLite" }));
    await waitFor(() =>
      expect(api.chat.answerElicitation).toHaveBeenCalledWith(
        "agent-1", "el-0123456789ab", "accept", { value: "SQLite" }, "chat-2",
      ),
    );
  });

  it("shows the further chat's own effort chip and switches that chat only (live 13.12.2026)", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({
      capabilities: {
        effortLevels: ["minimal", "low", "medium", "high"], canSwitchEffort: true, effort: "medium",
        effortLive: true, effortScope: "session",
      },
    }));
    renderView();
    const chip = screen.getByTestId("effort-chip");
    expect(chip).toHaveAttribute("data-level", "medium");
    await userEvent.setup().click(chip);
    const slider = screen.getByTestId("effort-slider");
    expect(slider).toHaveAttribute("max", "3");
    fireEvent.change(slider, { target: { value: "3" } });
    fireEvent.keyUp(slider, { key: "Enter" });
    await waitFor(() => expect(api.chat.setEffort).toHaveBeenCalledWith("agent-1", "high", "chat-2"));
  });

  it("the agent's own chat: the same controls without a chat id, as before", async () => {
    mockChatStream.mockReturnValue(mkStream({ state: working, pendingEchoes: queued }));
    renderView();
    await userEvent.setup().click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(api.chat.sendKeys).toHaveBeenCalledWith("agent-1", ["Escape"]));
    expect(api.chat.clearQueue).toHaveBeenCalledWith("agent-1");
  });
});

describe("ChatView — a paused chat", () => {
  const PAUSED = /This chat is paused/;

  it("says so in the chat for as long as the record says it", () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({ chatPaused: true }));
    renderView();
    expect(screen.getByTestId("chat-paused")).toHaveTextContent(PAUSED);
  });

  it("a refused send says it too, and the text is back in the field", async () => {
    vi.mocked(api.chat.sendText).mockRejectedValueOnce(new Error('API 409: {"reason":"chat_paused"}'));
    renderView();
    expect(screen.queryByTestId("chat-paused")).not.toBeInTheDocument();
    await send("precious words");
    await waitFor(() => expect(screen.getByTestId("chat-paused")).toHaveTextContent(PAUSED));
    expect(screen.getByRole("textbox")).toHaveValue("precious words");
  });

  it("the agent's own chat says it before anything is typed, and sends nothing", async () => {
    mockChatStream.mockReturnValue(mkStream({ paused: true }));
    renderView();
    expect(screen.getByTestId("chat-paused")).toHaveTextContent(PAUSED);
    await send("precious words");
    expect(api.chat.sendText).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toHaveValue("precious words");
    expect(screen.getByTestId("send-button")).toBeDisabled();
  });

  it("a refused send stops saying it once the record says the chat goes on", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockSendToChat.mockRejectedValueOnce(new Error('API 409: {"reason":"chat_paused"}'));
    const view = renderView();
    await send("precious words");
    await waitFor(() => expect(screen.getByTestId("chat-paused")).toBeInTheDocument());
    const again = (paused: boolean) => {
      mockRecord.mockReturnValue(mkRecord({ chatPaused: paused, chatPausedAt: Date.now() + 1 }));
      view.rerender(
        <ChatView agent={AGENT} hasTranscript detailLevel="normal" onDetailLevelChange={() => {}}
          centerView="chat" onCenterViewChange={() => {}} />,
      );
    };
    again(true); // the next read says paused
    expect(screen.getByTestId("chat-paused")).toBeInTheDocument();
    again(false); // and then that it goes on: the core is on again, or it came back
    await waitFor(() => expect(screen.queryByTestId("chat-paused")).not.toBeInTheDocument());
    expect(screen.getByTestId("send-button")).not.toBeDisabled();
  });

  describe("a refusal and the readings after it", () => {
    const view = () => (
      <ChatView agent={AGENT} hasTranscript detailLevel="normal" onDetailLevelChange={() => {}}
        centerView="chat" onCenterViewChange={() => {}} />
    );

    async function refused(readAgain = vi.fn()) {
      navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
      mockRecord.mockReturnValue(mkRecord({ chatPaused: false, chatPausedAt: 1, readAgain }));
      mockSendToChat.mockRejectedValueOnce(new Error('API 409: {"reason":"chat_paused"}'));
      const shown = renderView();
      await send("precious words");
      await waitFor(() => expect(screen.getByTestId("chat-paused")).toBeInTheDocument());
      return shown;
    }

    it("asks for a fresh reading at once", async () => {
      const readAgain = vi.fn();
      await refused(readAgain);
      expect(readAgain).toHaveBeenCalled();
    });

    it("a reading newer than the refusal that says it goes on clears it, without ever saying paused", async () => {
      const shown = await refused();
      mockRecord.mockReturnValue(mkRecord({ chatPaused: false, chatPausedAt: Date.now() + 1 }));
      shown.rerender(view());
      await waitFor(() => expect(screen.queryByTestId("chat-paused")).not.toBeInTheDocument());
      expect(screen.getByTestId("send-button")).not.toBeDisabled();
    });

    it("a reading from before the refusal does not", async () => {
      const shown = await refused();
      mockRecord.mockReturnValue(mkRecord({ chatPaused: false, chatPausedAt: 2 }));
      shown.rerender(view());
      expect(screen.getByTestId("chat-paused")).toBeInTheDocument();
    });
  });

  it("a further chat the record calls paused sends nothing either", async () => {
    navMock.params = new URLSearchParams("agent=agent-1&chat=chat-2");
    mockRecord.mockReturnValue(mkRecord({ chatPaused: true }));
    renderView();
    await send("precious words");
    expect(api.chat.sendText).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toHaveValue("precious words");
  });
});
