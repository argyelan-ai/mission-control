import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { api } from "../api";

// Pattern from api-agents-lifecycle.test.ts: spy on fetch + stub localStorage
// (request()'s getToken() reads it).

describe("api.chat", () => {
  let fetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    Object.defineProperty(globalThis, "localStorage", {
      value: {
        getItem: () => "tok",
        setItem: () => undefined,
        removeItem: () => undefined,
        clear: () => undefined,
      },
      configurable: true,
      writable: true,
    });
    fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 204 }));
  });

  afterEach(() => {
    fetchSpy?.mockRestore();
  });

  it("sendText normalizes CRLF and bare CR to LF before POSTing", async () => {
    await api.chat.sendText("a1", "line one\r\nline two\rline three");
    const [url, init] = fetchSpy.mock.calls[0] as [string, RequestInit];
    expect(String(url)).toContain("/agents/a1/chat/input");
    expect(init?.method).toBe("POST");
    const body = JSON.parse(init?.body as string);
    expect(body.text).toBe("line one\nline two\nline three");
  });

  it("sendText leaves already-LF text untouched", async () => {
    await api.chat.sendText("a1", "already\nnormalized");
    const [, init] = fetchSpy.mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init?.body as string);
    expect(body.text).toBe("already\nnormalized");
  });

  it("sendKeys POSTs the keys array as-is", async () => {
    await api.chat.sendKeys("a1", ["Escape", "Enter"]);
    const [url, init] = fetchSpy.mock.calls[0] as [string, RequestInit];
    expect(String(url)).toContain("/agents/a1/chat/keys");
    const body = JSON.parse(init?.body as string);
    expect(body.keys).toEqual(["Escape", "Enter"]);
  });

  // A further chat (chat record S2): every chat control names it, so the
  // answer, the stop and the queue reach that chat's own session — not the
  // agent's default chat (live: a card answer came back 409 not_pending).
  describe("chat controls of a further chat carry its chatId", () => {
    const bodyOf = (i = 0) => {
      const init = (fetchSpy.mock.calls[i] as [string, RequestInit])[1];
      return init?.body === undefined ? undefined : JSON.parse(init.body as string);
    };
    const urlOf = (i = 0) => String((fetchSpy.mock.calls[i] as [string, RequestInit])[0]);
    const json = (body: unknown) =>
      new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

    it("answerElicitation", async () => {
      fetchSpy.mockResolvedValue(json({ status: "answered" }));
      await api.chat.answerElicitation("a1", "el-0123456789ab", "accept", { value: "Yes" }, "chat-2");
      expect(urlOf()).toContain("/agents/a1/chat/elicitation/el-0123456789ab");
      expect(bodyOf()).toEqual({ action: "accept", content: { value: "Yes" }, chatId: "chat-2" });
      fetchSpy.mockResolvedValue(json({ status: "declined" }));
      await api.chat.answerElicitation("a1", "el-0123456789ab", "decline", undefined, "chat-2");
      expect(bodyOf(1)).toEqual({ action: "decline", chatId: "chat-2" });
    });

    it("a yes to a permission names what was seen", async () => {
      fetchSpy.mockResolvedValue(json({ status: "answered" }));
      await api.chat.answerElicitation("a1", "perm:1", "accept", { choice: "a" }, undefined, "f1");
      expect(bodyOf()).toEqual({ action: "accept", content: { choice: "a" }, question: "f1" });
    });

    it("clearQueue", async () => {
      fetchSpy.mockResolvedValue(json({ dropped: [] }));
      await api.chat.clearQueue("a1", "chat-2");
      expect(urlOf()).toContain("/agents/a1/chat/queue/clear");
      expect(bodyOf()).toEqual({ chatId: "chat-2" });
    });

    it("sendKeys, setEffort, setMode", async () => {
      await api.chat.sendKeys("a1", ["Escape"], "chat-2");
      await api.chat.setEffort("a1", "high", "chat-2");
      await api.chat.setMode("a1", "plan", "chat-2");
      expect(bodyOf(0)).toEqual({ keys: ["Escape"], chatId: "chat-2" });
      expect(bodyOf(1)).toEqual({ level: "high", chatId: "chat-2" });
      expect(bodyOf(2)).toEqual({ mode: "plan", chatId: "chat-2" });
    });

    it("without a chat id every control is the request it always was", async () => {
      fetchSpy.mockResolvedValue(json({ dropped: [] }));
      await api.chat.clearQueue("a1");
      expect(bodyOf(0)).toBeUndefined();
      fetchSpy.mockResolvedValue(new Response(null, { status: 204 }));
      await api.chat.sendKeys("a1", ["Escape"]);
      await api.chat.setEffort("a1", "high");
      await api.chat.setMode("a1", "plan");
      expect(bodyOf(1)).toEqual({ keys: ["Escape"] });
      expect(bodyOf(2)).toEqual({ level: "high" });
      expect(bodyOf(3)).toEqual({ mode: "plan" });
      fetchSpy.mockResolvedValue(json({ status: "cancelled" }));
      await api.chat.answerElicitation("a1", "el-0123456789ab", "cancel");
      expect(bodyOf(4)).toEqual({ action: "cancel" });
    });
  });

  it("history forwards limit and beforeUuid as query params", async () => {
    fetchSpy.mockResolvedValue(
      new Response(JSON.stringify({ events: [], session: { sessionId: "s1", live: true, startedAt: null }, hasMore: false }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    await api.chat.history("a1", { limit: 50, beforeUuid: "u9" });
    const [url] = fetchSpy.mock.calls[0] as [string, RequestInit];
    expect(String(url)).toContain("/agents/a1/chat/history");
    expect(String(url)).toContain("limit=50");
    expect(String(url)).toContain("before_uuid=u9");
  });

  it("diff defaults scope to worktree", async () => {
    fetchSpy.mockResolvedValue(
      new Response(JSON.stringify({}), { status: 200, headers: { "Content-Type": "application/json" } }),
    );
    await api.chat.diff("a1");
    const [url] = fetchSpy.mock.calls[0] as [string, RequestInit];
    expect(String(url)).toContain("/agents/a1/chat/diff?scope=worktree");
  });

  it("streamUrl builds the SSE endpoint", () => {
    expect(api.chat.streamUrl("a1")).toContain("/api/v1/agents/a1/chat/stream");
  });
});
