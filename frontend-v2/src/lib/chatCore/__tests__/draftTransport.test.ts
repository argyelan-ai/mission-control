import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatSession } from "../session";
import { draftTransport } from "../draftTransport";
import { Refused, Unreachable, type OutgoingMessage, type Transport } from "../transport";

const DOC = { rev: 1, title: null, harness: "omp", working: "no", turn: { status: "idle" }, settingsFrom: "agent", mode: { value: "default", options: [{ value: "default", name: "Default" }, { value: "plan", name: "Plan" }] }, effort: { confirmed: null, requested: null, levels: [{ value: "low", name: "Low" }, { value: "high", name: "High" }] } };

let urls: string[];
let real: { send: ReturnType<typeof vi.fn>; setMode: ReturnType<typeof vi.fn>; setEffort: ReturnType<typeof vi.fn> };
let create: ReturnType<typeof vi.fn<(id: string) => Promise<{ id: string }>>>;
const msg = (over: Partial<OutgoingMessage> = {}): OutgoingMessage => ({ messageId: "m1", text: "hello", attachments: [], ...over });

beforeEach(() => {
  urls = [];
  window.localStorage.clear();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    urls.push(String(url));
    return new Response(JSON.stringify(DOC), { status: 200, headers: { "Content-Type": "application/json" } });
  }));
  real = { send: vi.fn(async () => ({ delivery: null, duplicate: false })), setMode: vi.fn(async () => {}), setEffort: vi.fn(async () => {}) };
  create = vi.fn<(id: string) => Promise<{ id: string }>>(async () => ({ id: "chat-1" }));
});
afterEach(() => vi.unstubAllGlobals());

const make = () => draftTransport({ agentId: "a1", create, open: () => real as unknown as Transport });

describe("a chat that is not made yet", () => {
  it("asks only the agent's routes, and makes nothing, before the first message", async () => {
    const t = make();
    const first = await t.newest();
    await t.commands(new AbortController().signal);
    await t.files("x", new AbortController().signal);
    expect(first.state).toMatchObject({ settingsFrom: "agent", harness: "omp" });
    expect(create).not.toHaveBeenCalled();
    expect(urls.every((u) => u.includes("/chat-record/new-chat/a1/"))).toBe(true);
  });

  it("makes one chat for a double tap and hands the id over", async () => {
    const t = make();
    const [a, b] = await Promise.all([t.send(msg()), t.send(msg())]);
    expect(create).toHaveBeenCalledTimes(1);
    expect(real.send).toHaveBeenCalledTimes(2);
    expect(real.send.mock.calls.map((c) => c[0].messageId)).toEqual(["m1", "m1"]);
    expect([a.newChat, b.newChat]).toEqual([{ id: "chat-1" }, { id: "chat-1" }]);
  });

  it("asks again for the same chat when the line failed, never for a second", async () => {
    const t = make();
    real.send.mockRejectedValueOnce(new Unreachable("lost"));
    await expect(t.send(msg())).rejects.toBeInstanceOf(Unreachable);
    await expect(t.send(msg())).resolves.toMatchObject({ newChat: { id: "chat-1" } });
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("asks with an id of its own, the same on every try, so a lost answer never makes a second chat", async () => {
    const t = make();
    create.mockRejectedValueOnce(new Unreachable("no answer"));
    await expect(t.send(msg())).rejects.toBeInstanceOf(Unreachable);
    await t.send(msg());
    const ids = create.mock.calls.map((c) => c[0]);
    expect(ids).toHaveLength(2);
    expect(ids[0]).toMatch(/^[0-9a-f-]{36}$/);
    expect(ids[1]).toBe(ids[0]);
    expect(make().send(msg())).resolves.toBeDefined();
    await vi.waitFor(() => expect(create.mock.calls[2][0]).not.toBe(ids[0]));
  });

  it("keeps the id across a reload, then forgets it once the first line was taken", async () => {
    const first = make();
    create.mockRejectedValueOnce(new Unreachable("no answer"));
    await expect(first.send(msg())).rejects.toBeInstanceOf(Unreachable);
    const id = create.mock.calls[0][0];
    expect(Object.keys(window.localStorage).some((k) => k.includes("a1"))).toBe(true);

    create.mockClear();
    const afterReload = make();
    await expect(afterReload.send(msg())).resolves.toMatchObject({ newChat: { id: "chat-1" } });
    expect(create).toHaveBeenCalledTimes(1);
    expect(create.mock.calls[0][0]).toBe(id);

    const next = make();
    await next.send(msg());
    expect(create.mock.calls[1][0]).not.toBe(id);
  });

  it("two tabs with a new chat each make two chats", async () => {
    const one = make();
    const two = make();
    await one.send(msg());
    await two.send(msg());
    expect(create.mock.calls[1][0]).not.toBe(create.mock.calls[0][0]);
  });

  it("opens the chat a command opened, not the one it was typed in", async () => {
    real.send.mockResolvedValueOnce({ newChat: { id: "chat-9" } } as never);
    expect((await make().send(msg())).newChat).toEqual({ id: "chat-9" });
  });

  it("keeps mode and effort across a reload and forgets them with the first line", async () => {
    const t = make();
    await t.setMode("plan");
    await t.setEffort("high");

    const afterReload = make();
    expect((await afterReload.newest()).state).toMatchObject({ mode: { value: "plan" }, effort: { confirmed: "high" } });
    await afterReload.send(msg());
    expect(real.setMode).toHaveBeenCalledWith("plan");
    expect(real.setEffort).toHaveBeenCalledWith("high");

    const next = make();
    expect((await next.newest()).state).toMatchObject({ mode: { value: "default" }, effort: { confirmed: null } });
  });

  it("drops a stored id the server says is taken and uses a fresh one on the next try", async () => {
    const first = make();
    const oldId = (await (async () => {
      create.mockRejectedValueOnce(new Refused(409, "id_taken"));
      await expect(first.send(msg())).rejects.toMatchObject({ status: 409 });
      return create.mock.calls[0][0];
    })());
    const second = make();
    create.mockClear();
    await expect(second.send(msg())).resolves.toMatchObject({ newChat: { id: "chat-1" } });
    expect(create).toHaveBeenCalledTimes(1);
    const secondId = create.mock.calls[0][0];
    expect(secondId).not.toBe(oldId);

    create.mockClear();
    create.mockRejectedValueOnce(new Error('API 409: {"detail":"id_taken"}'));
    const third = make();
    await expect(third.send(msg())).rejects.toBeInstanceOf(Refused);
    const rejectedId = create.mock.calls[0][0];
    expect(rejectedId).not.toBe(secondId);
    await third.send(msg());
    expect(create.mock.calls[1][0]).not.toBe(rejectedId);
  });

  it("behaves as today when localStorage throws", async () => {
    const denied = () => {
      throw new Error("denied");
    };
    const spyGet = vi.spyOn(Storage.prototype, "getItem").mockImplementation(denied);
    const spySet = vi.spyOn(Storage.prototype, "setItem").mockImplementation(denied);
    const spyRemove = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(denied);
    try {
      const t = make();
      await t.setMode("plan");
      await expect(t.send(msg())).resolves.toMatchObject({ newChat: { id: "chat-1" } });
    } finally {
      spyGet.mockRestore();
      spySet.mockRestore();
      spyRemove.mockRestore();
    }
  });

  it("begins anew when the chat could not be made, and says why", async () => {
    const t = make();
    create.mockRejectedValueOnce(new Error('API 409: {"detail":"no_journal"}'));
    await expect(t.send(msg())).rejects.toMatchObject({ reason: "no_journal" });
    await expect(t.send(msg())).resolves.toMatchObject({ newChat: { id: "chat-1" } });
    expect(create).toHaveBeenCalledTimes(2);
    expect(real.send).toHaveBeenCalledTimes(1);
  });

  it("shows what was chosen and gives it to the chat before the first line", async () => {
    const t = make();
    await t.newest();
    await t.setMode("plan");
    await t.setEffort("high");
    const page = await t.changes(1);
    expect(page.state).toMatchObject({ rev: 3, mode: { value: "plan" }, effort: { confirmed: "high" } });
    const order: string[] = [];
    real.setMode.mockImplementation(async () => void order.push("mode"));
    real.setEffort.mockImplementation(async () => void order.push("effort"));
    real.send.mockImplementation(async () => (order.push("send"), { delivery: null, duplicate: false }));
    await t.send(msg());
    expect(order).toEqual(["mode", "effort", "send"]);
  });

  it("does not lose the line when the chat refuses the choice", async () => {
    const t = make();
    await t.setMode("plan");
    real.setMode.mockRejectedValue(new Refused(409, "unsupported"));
    await expect(t.send(msg())).resolves.toMatchObject({ newChat: { id: "chat-1" } });
  });

  it("through a session: the line leaves the outbox once, the chat opens; a failure keeps text and files", async () => {
    const files = [{ id: "f1", name: "a.png", size: 3, mime: "image/png" }];
    const s = new ChatSession("new-a1", make(), { storage: window.localStorage, online: () => true, newId: () => "id1" });
    s.start();
    await vi.waitFor(() => expect(s.getSnapshot().store.loaded).toBe(true));
    real.send.mockRejectedValueOnce(new Refused(409, "agent_unreachable"));
    s.send("hello", files);
    await vi.waitFor(() => expect(s.getSnapshot().outbox[0]?.phase).toBe("failed"));
    expect(s.getSnapshot().outbox[0]).toMatchObject({ text: "hello", attachments: files });
    expect(s.getSnapshot().newChat).toBeNull();
    s.retryLocal("id1");
    await vi.waitFor(() => expect(s.getSnapshot().newChat).toBe("chat-1"));
    expect(s.getSnapshot().outbox).toEqual([]);
    expect(create).toHaveBeenCalledTimes(1);
    s.stop();
  });

  it("the server has the first line but its answer was lost: the chat opens all the same, and the next new chat is another one", async () => {
    real.send.mockRejectedValue(new Unreachable("answer lost"));
    const known = { ...real, message: vi.fn(async () => ({ delivery: { state: "queued" } })) };
    const s = new ChatSession("new-a1", draftTransport({ agentId: "a1", create, open: () => known as unknown as Transport }), { storage: window.localStorage, online: () => true, newId: () => "id1" });
    s.start();
    await vi.waitFor(() => expect(s.getSnapshot().store.loaded).toBe(true));
    s.send("hello", []);
    await vi.waitFor(() => expect(s.getSnapshot().newChat).toBe("chat-1"));
    expect(s.getSnapshot().outbox).toEqual([]);
    s.stop();
    real.send.mockResolvedValue({ delivery: null, duplicate: false });
    await make().send(msg({ messageId: "m2" }));
    expect(create.mock.calls[1][0]).not.toBe(create.mock.calls[0][0]);
  });

  it.each(["withdrawn", "dismissed"])("a first line the server gave back (%s) opens no chat", async (state) => {
    const t = draftTransport({ agentId: "a1", create, open: () => ({ ...real, message: async () => ({ delivery: { state } }) }) as unknown as Transport });
    real.send.mockRejectedValueOnce(new Unreachable("lost"));
    await expect(t.send(msg())).rejects.toBeInstanceOf(Unreachable);
    expect(await t.message("m1")).toEqual({ delivery: { state } });
  });
});
