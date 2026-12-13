/**
 * useRecordChat — a further chat read from the chat record (chats slice S2).
 * `request` is mocked: what the hook asks, what it makes of the answer, and
 * the 404 that means "record off → show the agent's own chat".
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { RecordChat } from "@/lib/api";
import type { ChatEvent, MessageEvent, PreviewEvent, ToolEvent } from "@/lib/chatTypes";
import { ECHO_CONFIRM_TIMEOUT_MS } from "@/hooks/useChatStream";
import {
  furtherChatHref,
  furtherChatLabel,
  newChatIdOf,
  RECORD_CHAT_AWAIT_CEILING_MS,
  RECORD_CHAT_FAST_POLL_MS,
  RECORD_CHAT_POLL_MS,
  RECORD_CHAT_POLL_PAGE,
  sendToChat,
  useRecordChat,
} from "./useRecordChat";

const requestMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", () => ({
  request: requestMock,
  sseUrls: { recordChat: (id: string) => `/api/v1/chat-record/chats/${id}/stream` },
}));
/* The live stream: every useSSE call is recorded; `emit` plays a frame into
   the newest enabled subscription of a URL. */
const sseMock = vi.hoisted(() => {
  const calls: { url: string; enabled: boolean; onEvent?: (n: string, d: Record<string, unknown>) => void }[] = [];
  return {
    calls,
    emit(url: string, name: string, data: object) {
      const sub = [...calls].reverse().find((c) => c.url === url && c.enabled);
      if (!sub?.onEvent) throw new Error(`no live subscription for ${url}`);
      sub.onEvent(name, data as Record<string, unknown>);
    },
  };
});
vi.mock("@/lib/sse", () => ({
  useSSE: (url: string, opts: { enabled?: boolean; onEvent?: (n: string, d: Record<string, unknown>) => void } = {}) => {
    sseMock.calls.push({ url, enabled: opts.enabled !== false && !!url, onEvent: opts.onEvent });
  },
}));

function msg(uuid: string, role: MessageEvent["role"], text: string): MessageEvent {
  return { kind: "message", uuid, ts: "2026-11-19T10:00:00Z", role, text, model: null, sidechain: false };
}
function tool(uuid: string, status: ToolEvent["status"] = "error"): ToolEvent {
  return {
    kind: "tool", uuid, ts: "2026-11-19T10:00:01Z", name: "bash", title: "bash", detail: {},
    toolUseId: uuid, result: "failed", status, stats: null, sidechain: false,
  };
}
function page(events: ChatEvent[], hasMore = false) {
  return {
    events: events.map((e, i) => ({ id: `ev-${(e as MessageEvent).uuid}`, seq: i, sessionId: "s", event: e })),
    hasMore,
  };
}
const historyCalls = () =>
  requestMock.mock.calls.map((c) => c[0] as string).filter((p) => p.includes("/history"));

type Answer = unknown | Error;
function answer(history: () => Answer, chats: RecordChat[] = []) {
  requestMock.mockImplementation(async (path: string) => {
    if (path === "/api/v1/chat-record/chats") return { chats };
    if (path.includes("/history")) {
      const a = history();
      if (a instanceof Error) throw a;
      return a;
    }
    return undefined;
  });
}

beforeEach(() => {
  requestMock.mockReset();
  sseMock.calls.length = 0;
});
afterEach(() => vi.useRealTimers());

describe("useRecordChat", () => {
  it("asks nothing without a chat id", () => {
    const { result } = renderHook(() => useRecordChat(null));
    expect(requestMock).not.toHaveBeenCalled();
    expect(result.current.disabled).toBe(false);
  });

  it("loads the chat's history from the record", async () => {
    answer(() => page([msg("a", "user", "hi"), msg("b", "assistant", "hello back")]));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(2));
    expect(requestMock).toHaveBeenCalledWith("/api/v1/chat-record/chats/chat-2/history?limit=500");
    expect(result.current.loading).toBe(false);
    expect(result.current.disabled).toBe(false);
    // Read and quiet = ready, never "unknown".
    expect(result.current.state?.status).toBe("idle");
  });

  it("a card row of the record reaches the timeline; a switch row still does not (chat.event, ADR-113 PR E1)", async () => {
    // Fixtures only: nothing writes `kind = card` rows before PR W.
    const cardRow = {
      kind: "card", uuid: "c", ts: "2026-11-19T10:00:02Z", cardKind: "run", ref: "chat-9",
      origin: { by: "mc", at: "2026-11-19T10:00:02Z" }, v: 1,
    } as unknown as ChatEvent;
    const switchRow = { kind: "switch", uuid: "s", ts: "2026-11-19T10:00:03Z", status: "done" } as unknown as ChatEvent;
    answer(() => page([msg("a", "user", "hi"), cardRow, switchRow, msg("b", "assistant", "hello back")]));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(3));
    expect(result.current.events.map((e) => e.kind)).toEqual(["message", "card", "message"]);
  });

  it("404 chat_record_disabled (record off) → disabled", async () => {
    answer(() => new Error('API 404: {"detail":{"reason":"chat_record_disabled"}}'));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.disabled).toBe(true));
  });

  it("another failure is not 'off' — the chat stays a further chat", async () => {
    answer(() => new Error("API 500: boom"));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.error).not.toBeNull());
    expect(result.current.disabled).toBe(false);
  });

  it("an echo stays until its message is in the record, then the answer ends 'sent'", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let events = [msg("a", "user", "old")];
    answer(() => page(events));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(1));
    act(() => result.current.echoSent("new question"));
    expect(result.current.pendingEchoes.map((e) => e.text)).toEqual(["new question"]);
    expect(result.current.awaitingResponse).toBe(true);

    events = [...events, msg("b", "user", "new question")];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_FAST_POLL_MS + 10);
    });
    await waitFor(() => expect(result.current.pendingEchoes).toHaveLength(0));
    expect(result.current.awaitingResponse).toBe(true);

    events = [...events, msg("c", "assistant", "the answer")];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_FAST_POLL_MS + 10);
    });
    await waitFor(() => expect(result.current.awaitingResponse).toBe(false));
    expect(result.current.events).toHaveLength(3);
  });

  it("a turn that ends with only a tool card (no assistant text) still ends 'sent'", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let events: ChatEvent[] = [msg("a", "user", "old")];
    answer(() => page(events));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(1));
    act(() => result.current.echoSent("do it"));
    events = [...events, msg("b", "user", "do it"), tool("t1")];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_FAST_POLL_MS + 10);
    });
    await waitFor(() => expect(result.current.awaitingResponse).toBe(false));
    expect(result.current.pendingEchoes).toHaveLength(0);
  });

  it("'sent' never stays up for good: a hard ceiling ends it when nothing comes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(() => page([msg("a", "user", "old")]));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(1));
    act(() => result.current.echoSent("hello"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_AWAIT_CEILING_MS - 1_000);
    });
    expect(result.current.awaitingResponse).toBe(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(result.current.awaitingResponse).toBe(false);
  });

  it("an echo the record never confirms turns 'unconfirmed' like in the agent's own chat, and the fast poll ends", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(() => page([msg("a", "user", "old")]));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(1));
    act(() => result.current.echoSent("hello"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ECHO_CONFIRM_TIMEOUT_MS + 2_000);
    });
    expect(result.current.pendingEchoes[0]?.status).toBe("unconfirmed");
    // Past the ceiling nothing is pending any more → back to the quiet poll.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_AWAIT_CEILING_MS);
    });
    const before = historyCalls().length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS * 2 + 10);
    });
    expect(historyCalls().length - before).toBe(2);
  });

  it("names the chat's own model and its running turn from the record (operator finding 29.11.2026)", async () => {
    answer(() => ({ ...page([msg("a", "user", "build it")]), chat: { id: "chat-2", title: "x", harness: "omp", model: "GLM-5.3-Flash-EXL3", turnState: "busy", turnStateAt: "2026-11-19T10:00:05Z" } }));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(1));
    expect(result.current.chatModel).toBe("GLM-5.3-Flash-EXL3");
    // A busy turn is "working", not the quiet "ready" the record used to claim.
    expect(result.current.state?.status).toBe("working");
  });

  it("a message sent into a running turn is queued and visible, and 'Sent' does not cover the working agent", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(() => ({ ...page([msg("a", "user", "build it"), tool("t1", "done")]), chat: { id: "chat-2", title: "x", harness: "omp", model: "m", turnState: "busy", turnStateAt: "2026-11-19T10:00:05Z" } }));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.state?.status).toBe("working"));
    act(() => result.current.echoSent("also add foam", true));
    expect(result.current.pendingEchoes.map((e) => e.text)).toEqual(["also add foam"]);
    expect(result.current.awaitingResponse).toBe(false);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ECHO_CONFIRM_TIMEOUT_MS + 2_000);
    });
    // Held behind the running reply: queued, never accused "unconfirmed".
    expect(result.current.pendingEchoes[0]?.status).toBe("queued");
  });

  it("taking back a queued message drops its row at once and hands its text back (live 13.12.2026)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer(() => ({ ...page([msg("a", "user", "build it"), tool("t1", "done")]), chat: { id: "chat-2", title: "x", harness: "omp", model: "m", turnState: "busy", turnStateAt: "2026-11-19T10:00:05Z" } }));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.state?.status).toBe("working"));
    act(() => result.current.echoSent("also add foam", true));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ECHO_CONFIRM_TIMEOUT_MS + 2_000);
    });
    expect(result.current.pendingEchoes[0]?.status).toBe("queued");
    let taken: string[] = [];
    act(() => {
      taken = result.current.withdrawQueued();
    });
    expect(taken).toEqual(["also add foam"]);
    // The row is gone without a reload — before, it stood until one.
    expect(result.current.pendingEchoes).toEqual([]);
    // Nothing queued left: a second take-back hands nothing back.
    let again: string[] = ["x"];
    act(() => {
      again = result.current.withdrawQueued();
    });
    expect(again).toEqual([]);
  });

  it("taking back leaves a message that is still on its way", async () => {
    answer(() => page([msg("a", "user", "old")]));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.loading).toBe(false));
    act(() => result.current.echoSent("on its way"));
    let taken: string[] = ["x"];
    act(() => {
      taken = result.current.withdrawQueued();
    });
    expect(taken).toEqual([]);
    expect(result.current.pendingEchoes.map((e) => e.text)).toEqual(["on its way"]);
  });

  it("a send from rest ends 'Sent' as soon as the record says the turn runs", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let turnState = "idle";
    let turnStateAt = "2026-11-19T10:00:05Z";
    answer(() => ({ ...page([msg("a", "user", "old")]), chat: { id: "chat-2", title: "x", harness: "omp", model: "m", turnState, turnStateAt } }));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.state?.status).toBe("idle"));
    act(() => result.current.echoSent("hello", false));
    expect(result.current.awaitingResponse).toBe(true);
    turnState = "busy";
    turnStateAt = new Date(Date.now() + 1_000).toISOString();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_FAST_POLL_MS + 10);
    });
    await waitFor(() => expect(result.current.awaitingResponse).toBe(false));
    expect(result.current.state?.status).toBe("working");
  });

  it("'Sent' ends on the server's own stamp moving on — a browser clock ahead of the server does not matter", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let turnState = "idle";
    let turnStateAt = "2026-11-19T10:00:05Z";
    answer(() => ({ ...page([msg("a", "user", "old")]), chat: { id: "chat-2", title: "x", harness: "omp", model: "m", turnState, turnStateAt } }));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.state?.status).toBe("idle"));
    act(() => result.current.echoSent("hello", false));
    // Busy, but the stamp has not moved since the send: not yet a sign.
    turnState = "busy";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_FAST_POLL_MS + 10);
    });
    expect(result.current.awaitingResponse).toBe(true);
    // The stamp moves on — still long before the browser's "now" (skew).
    turnStateAt = "2026-11-19T10:00:09Z";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_FAST_POLL_MS + 10);
    });
    await waitFor(() => expect(result.current.awaitingResponse).toBe(false));
  });

  it("after the first read the poll asks only a small page, merged by event id", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let events: ChatEvent[] = [msg("a", "user", "hi"), msg("b", "assistant", "hello")];
    answer(() => page(events));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(2));
    events = [...events, msg("c", "assistant", "more")];
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS + 10);
    });
    await waitFor(() => expect(result.current.events).toHaveLength(3));
    const calls = historyCalls();
    expect(calls[0]).toBe("/api/v1/chat-record/chats/chat-2/history?limit=500");
    expect(calls[calls.length - 1]).toBe(`/api/v1/chat-record/chats/chat-2/history?limit=${RECORD_CHAT_POLL_PAGE}`);
  });

  it("a small page with nothing known in it (a gap) reads the full page again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let full = page([msg("a", "user", "hi")]);
    let small = full;
    requestMock.mockImplementation(async (path: string) => {
      if (path === "/api/v1/chat-record/chats") return { chats: [] };
      if (path.endsWith(`limit=${RECORD_CHAT_POLL_PAGE}`)) return small;
      if (path.includes("/history")) return full;
      return undefined;
    });
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(1));
    full = page([msg("a", "user", "hi"), msg("g1", "assistant", "gap 1"), msg("g2", "assistant", "gap 2")]);
    small = page([msg("g2", "assistant", "gap 2")], true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS + 10);
    });
    await waitFor(() => expect(result.current.events).toHaveLength(3));
  });

  it("a send before the first read lands is still matched against that read", async () => {
    let release: (v: unknown) => void = () => {};
    requestMock.mockImplementation((path: string) => {
      if (path === "/api/v1/chat-record/chats") return Promise.resolve({ chats: [] });
      return new Promise((resolve) => {
        release = resolve;
      });
    });
    const { result } = renderHook(() => useRecordChat("chat-2"));
    act(() => result.current.echoSent("quick"));
    const now = new Date().toISOString();
    await act(async () => {
      release(page([{ ...msg("a", "user", "quick"), ts: now }, { ...msg("b", "assistant", "ok"), ts: now }]));
    });
    await waitFor(() => expect(result.current.events).toHaveLength(2));
    expect(result.current.pendingEchoes).toHaveLength(0);
    expect(result.current.awaitingResponse).toBe(false);
  });

  it("…but an old line of the same text in that first read does not claim the send", async () => {
    let release: (v: unknown) => void = () => {};
    requestMock.mockImplementation((path: string) => {
      if (path === "/api/v1/chat-record/chats") return Promise.resolve({ chats: [] });
      return new Promise((resolve) => {
        release = resolve;
      });
    });
    const { result } = renderHook(() => useRecordChat("chat-2"));
    act(() => result.current.echoSent("ok"));
    await act(async () => {
      // Hours old: the fixture's 10:00 stamp, long before this send.
      release(page([{ ...msg("a", "user", "ok"), ts: "2020-01-01T10:00:00Z" }, msg("b", "assistant", "fine")]));
    });
    await waitFor(() => expect(result.current.events).toHaveLength(2));
    expect(result.current.pendingEchoes).toHaveLength(1);
    expect(result.current.awaitingResponse).toBe(true);
  });

  it("'Chat not found' is not 'record off': missing, not disabled", async () => {
    answer(() => new Error('API 404: {"detail":"Chat not found"}'));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.missing).toBe(true));
    expect(result.current.disabled).toBe(false);
  });

  it("the first page never retires an echo (old text that happens to match)", async () => {
    answer(() => page([msg("a", "user", "ok")]));
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.events).toHaveLength(1));
    act(() => result.current.echoSent("ok"));
    expect(result.current.pendingEchoes).toHaveLength(1);
  });
});

describe("further chat helpers", () => {
  it("furtherChatHref names agent and chat", () => {
    expect(furtherChatHref("a 1", "c/2")).toBe("/sessions?agent=a%201&chat=c%2F2");
  });

  it("newChatIdOf reads the input route's 201 body only", () => {
    expect(newChatIdOf({ newChat: { id: "chat-3", title: "Cody" } })).toBe("chat-3");
    expect(newChatIdOf(undefined)).toBeNull();
    expect(newChatIdOf({})).toBeNull();
    expect(newChatIdOf({ newChat: { id: "" } })).toBeNull();
  });

  it("sendToChat posts the text with chatId to the agent's input route", async () => {
    requestMock.mockResolvedValue(undefined);
    await sendToChat("agent-1", "chat-2", "a\r\nb");
    expect(requestMock).toHaveBeenCalledWith("/api/v1/agents/agent-1/chat/input", {
      method: "POST",
      body: JSON.stringify({ text: "a\nb", chatId: "chat-2" }),
    });
  });

  it("furtherChatLabel numbers like the chat list (created order, agent row = 1)", () => {
    const mk = (id: string, createdAt: string, title = "Cody"): RecordChat => ({
      id, title, harness: "omp", model: null, legacyAgentId: "agent-1", agentDefault: false,
      nativeSessionId: null, pinned: false, archived: false, lastActivityAt: null, createdAt,
    });
    const chats = [mk("late", "2026-11-19T12:00:00Z"), mk("early", "2026-11-19T08:00:00Z"), mk("named", "2026-11-19T13:00:00Z", "Refactor")];
    const fmt = (name: string, n: number) => `${name} · chat ${n}`;
    const agent = { id: "agent-1", name: "Cody" };
    expect(furtherChatLabel(chats, agent, "early", fmt)).toBe("Cody · chat 2");
    expect(furtherChatLabel(chats, agent, "late", fmt)).toBe("Cody · chat 3");
    expect(furtherChatLabel(chats, agent, "named", fmt)).toBe("Refactor");
    expect(furtherChatLabel(chats, agent, "missing", fmt)).toBeNull();
  });

  describe("live answer of a further chat (04.12.2026)", () => {
    const LIVE = "/api/v1/chat-record/chats/chat-7/stream";
    function preview(text: string, ts = "2026-11-19T10:00:09Z"): PreviewEvent {
      return { kind: "preview", uuid: null, ts, text, source: "acp" };
    }

    it("streams the answer being written, like the agent's own chat", async () => {
      answer(() => ({ ...page([msg("a", "user", "tell me")]), chat: { id: "chat-7", title: "x", harness: "omp", model: "m", turnState: "busy", turnStateAt: "2026-11-19T10:00:05Z" } }));
      const { result } = renderHook(() => useRecordChat("chat-7"));
      await waitFor(() => expect(result.current.events).toHaveLength(1));
      expect(sseMock.calls.some((c) => c.url === LIVE && c.enabled)).toBe(true);

      act(() => sseMock.emit(LIVE, "chat_event", preview("Hello")));
      expect(result.current.preview?.text).toBe("Hello");
      act(() => sseMock.emit(LIVE, "chat_event", preview("Hello from chat seven")));
      expect(result.current.preview?.text).toBe("Hello from chat seven");
    });

    it("the finished answer replaces the live one, and later polls never end the next turn's", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      let events: ChatEvent[] = [msg("a", "user", "one")];
      answer(() => ({ ...page(events), chat: { id: "chat-7", title: "x", harness: "omp", model: "m", turnState: "busy", turnStateAt: "2026-11-19T10:00:05Z" } }));
      const { result } = renderHook(() => useRecordChat("chat-7"));
      await waitFor(() => expect(result.current.events).toHaveLength(1));
      act(() => sseMock.emit(LIVE, "chat_event", preview("first answer", "2026-11-19T10:00:06Z")));
      expect(result.current.preview?.text).toBe("first answer");

      events = [msg("a", "user", "one"), { ...msg("b", "assistant", "first answer"), ts: "2026-11-19T10:00:07Z" }, { ...msg("c", "user", "two"), ts: "2026-11-19T10:00:08Z" }];
      await act(async () => { await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS + 10); });
      await waitFor(() => expect(result.current.events).toHaveLength(3));
      expect(result.current.preview).toBeNull();

      // The next turn streams; the record keeps sending the old answer on
      // every poll — the live answer must stay.
      act(() => sseMock.emit(LIVE, "chat_event", preview("second ans", "2026-11-19T10:00:09Z")));
      await act(async () => { await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS + 10); });
      await act(async () => { await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS + 10); });
      expect(result.current.preview?.text).toBe("second ans");
    });

    it("a turn that ended without an answer row does not leave its live answer standing", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      let turnState = "busy";
      answer(() => ({ ...page([msg("a", "user", "go")]), chat: { id: "chat-7", title: "x", harness: "omp", model: "m", turnState, turnStateAt: "2026-11-19T10:00:05Z" } }));
      const { result } = renderHook(() => useRecordChat("chat-7"));
      await waitFor(() => expect(result.current.events).toHaveLength(1));
      act(() => sseMock.emit(LIVE, "chat_event", preview("half an ans")));
      turnState = "idle";
      await act(async () => { await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS + 10); });
      expect(result.current.preview?.text).toBe("half an ans"); // one idle read: the answer row may still come
      await act(async () => { await vi.advanceTimersByTimeAsync(RECORD_CHAT_POLL_MS + 10); });
      expect(result.current.preview).toBeNull();
    });

    it("an earlier session (read only) opens no live stream", async () => {
      answer(() => page([msg("a", "user", "old")]));
      const { result } = renderHook(() => useRecordChat("chat-7", true, { sessionId: "s-old" }));
      await waitFor(() => expect(result.current.loading).toBe(false));
      expect(sseMock.calls.some((c) => c.enabled)).toBe(false);
    });
  });
});

describe("useRecordChat — the further chat's effort chip", () => {
  const OWN: RecordChat = {
    id: "chat-own", title: "Cody", harness: "omp", model: null, legacyAgentId: "agent-1", agentDefault: true,
    nativeSessionId: null, pinned: false, archived: false, lastActivityAt: null, createdAt: "2026-11-01T00:00:00Z",
  };
  const TWO: RecordChat = { ...OWN, id: "chat-2", agentDefault: false, createdAt: "2026-11-19T08:00:00Z" };
  const LEVELS = {
    effortLevels: ["minimal", "low", "medium", "high"], canSwitchEffort: true, effort: "medium",
    effortShared: false, effortReason: null, effortLive: true, effortScope: "session",
  };
  const effortCalls = () =>
    requestMock.mock.calls.map((c) => c[0] as string).filter((p) => p.includes("/chat/effort"));

  function answerWithEffort(chats: RecordChat[]) {
    requestMock.mockImplementation(async (path: string) => {
      if (path === "/api/v1/chat-record/chats") return { chats };
      if (path.includes("/history")) return page([msg("a", "user", "hi")]);
      if (path.includes("/chat/effort")) return LEVELS;
      return undefined;
    });
  }

  it("reads the chat's own levels and level from its agent, naming the chat", async () => {
    answerWithEffort([OWN, TWO]);
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(result.current.capabilities).not.toBeNull());
    expect(effortCalls()).toEqual(["/api/v1/agents/agent-1/chat/effort?chatId=chat-2"]);
    expect(result.current.capabilities?.effortLevels).toEqual(["minimal", "low", "medium", "high"]);
    expect(result.current.capabilities?.effort).toBe("medium");
  });

  it("asks nothing for an earlier session (read only) or without a chat", async () => {
    answerWithEffort([OWN, TWO]);
    const { result } = renderHook(() => useRecordChat("chat-2", false, { sessionId: "s-old" }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    renderHook(() => useRecordChat(null));
    await act(async () => {
      await Promise.resolve();
    });
    expect(effortCalls()).toEqual([]);
    expect(result.current.capabilities).toBeNull();
  });

  it("a refused read leaves no chip (null), never a guessed one", async () => {
    requestMock.mockImplementation(async (path: string) => {
      if (path === "/api/v1/chat-record/chats") return { chats: [OWN, TWO] };
      if (path.includes("/history")) return page([msg("a", "user", "hi")]);
      if (path.includes("/chat/effort")) throw new Error("API 409: input_not_supported");
      return undefined;
    });
    const { result } = renderHook(() => useRecordChat("chat-2"));
    await waitFor(() => expect(effortCalls()).toHaveLength(1));
    await act(async () => {
      await Promise.resolve();
    });
    expect(result.current.capabilities).toBeNull();
  });
});
