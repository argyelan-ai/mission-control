import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";

const api = vi.hoisted(() => ({ chats: [] as unknown[], liveChats: vi.fn() }));
vi.mock("@/lib/api", () => ({ api: { chatRecord: { liveChats: api.liveChats } } }));

import { useLiveSteps } from "../useLiveSteps";

const row = { key: "agent:a1", kind: "agent" as const, id: "a1", chatId: undefined, state: "idle" as const };
const chat = (working: boolean) => ({ chatId: "c1", agentId: "a1", main: true, working, waiting: false, step: working ? { kind: "read", target: "a.csv" } : null });
const entries = [row];

function setup() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
  return renderHook(() => useLiveSteps(entries), { wrapper });
}
const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

beforeEach(() => {
  vi.useFakeTimers();
  api.liveChats.mockReset().mockImplementation(async () => ({ chats: api.chats }));
});
afterEach(() => vi.useRealTimers());

describe("useLiveSteps", () => {
  it("asks every 2 s while a chat works", async () => {
    api.chats = [chat(true)];
    setup();
    await tick(10);
    expect(api.liveChats).toHaveBeenCalledTimes(1);
    await tick(2_000);
    expect(api.liveChats).toHaveBeenCalledTimes(2);
    await tick(2_000);
    expect(api.liveChats).toHaveBeenCalledTimes(3);
  });

  it("asks only every 10 s while nothing works", async () => {
    api.chats = [];
    setup();
    await tick(10);
    await tick(8_000);
    expect(api.liveChats).toHaveBeenCalledTimes(1);
    await tick(2_100);
    expect(api.liveChats).toHaveBeenCalledTimes(2);
  });

  it("gives the same map while the answer says the same", async () => {
    api.chats = [chat(true)];
    const { result } = setup();
    await tick(10);
    const first = result.current;
    expect(first.get("agent:a1")).toEqual({ step: { kind: "read", target: "a.csv" } });
    await tick(2_000);
    expect(api.liveChats).toHaveBeenCalledTimes(2);
    expect(result.current).toBe(first);
  });

  it("drops the line when the chat stops working", async () => {
    api.chats = [chat(true)];
    const { result } = setup();
    await tick(10);
    expect(result.current.size).toBe(1);
    api.chats = [];
    await tick(2_000);
    expect(result.current.size).toBe(0);
  });

  it("drops the old line when the next look fails, and looks again in 10 s", async () => {
    api.chats = [chat(true)];
    const { result } = setup();
    await tick(10);
    expect(result.current.size).toBe(1);
    // A failed look says nothing about now: the line from before must not stay.
    api.liveChats.mockRejectedValue(new Error("down"));
    await tick(2_000);
    expect(api.liveChats).toHaveBeenCalledTimes(2);
    expect(result.current.size).toBe(0);
    await tick(8_000);
    expect(api.liveChats).toHaveBeenCalledTimes(2);
    api.liveChats.mockImplementation(async () => ({ chats: api.chats }));
    await tick(2_100);
    expect(api.liveChats).toHaveBeenCalledTimes(3);
    expect(result.current.size).toBe(1);
  });

  it("no stream: it never opens an event source", async () => {
    const source = vi.fn();
    vi.stubGlobal("EventSource", source);
    api.chats = [chat(true)];
    setup();
    await tick(2_100);
    expect(source).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });
});
