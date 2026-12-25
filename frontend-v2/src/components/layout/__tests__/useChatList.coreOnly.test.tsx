/**
 * One chat view: with the chat core running (the record's `coreOn`) the shell's
 * chat list holds only chats of the core, and what waits among the older
 * chats is counted apart. With the core off the list is exactly the one before.
 */
import { describe, expect, it, vi, afterEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { api } from "@/lib/api";
import { useChatList } from "../useChatList";

vi.mock("next/navigation", () => ({ usePathname: () => "/sessions" }));
vi.mock("@/hooks/useInbox", () => ({
  useInbox: () => ({
    count: 1,
    headQuestions: [],
    approvals: [{ agent_id: "a2", status: "pending" }],
  }),
}));

const agent = (id: string, name: string) => ({ id, name, status: "idle", last_task_activity_at: "2026-12-24T08:00:00Z", updated_at: "" });
const rec = (over: Record<string, unknown>) => ({
  id: "c-1", title: "Core one", harness: "omp", legacyAgentId: "a1", agentDefault: false, archived: false,
  lastActivityAt: "2026-12-24T09:00:00Z", createdAt: "2026-12-24T08:00:00Z", core: true, ...over,
});

function wrap() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

function arrange(list: unknown) {
  vi.spyOn(api.agents, "listDockerSessions").mockResolvedValue([agent("a1", "Nova"), agent("a2", "Rex")] as never);
  vi.spyOn(api.agents, "listHostSessions").mockResolvedValue([]);
  vi.spyOn(api.groups, "list").mockResolvedValue([{ id: "g1", name: "Room", status: "idle", created_at: "2026-12-24T07:00:00Z", last_message: null }] as never);
  vi.spyOn(api.chatRecord, "listChats").mockImplementation(() => (list instanceof Promise ? list : Promise.resolve(list)) as never);
}

afterEach(() => vi.restoreAllMocks());

describe("useChatList — the core runs", () => {
  it("lists only chats of the core; the agents' own chats and groups are not rows; the old waiting chat is counted apart", async () => {
    arrange({ enabled: true, coreOn: true, chats: [rec({}), rec({ id: "c-2", core: false })] });
    const { result } = renderHook(() => useChatList(), { wrapper: wrap() });
    await waitFor(() => expect(result.current.loaded).toBe(true));
    const keys = [...result.current.waiting, ...result.current.today, ...result.current.earlier].map((e) => e.key);
    expect(keys).toEqual(["chat:c-1"]);
    expect(result.current.coreOn).toBe(true);
    expect(result.current.olderCount).toBe(4); // two agents, a chat of today's kind and a group
    expect(result.current.olderWaiting).toBe(1); // Rex has a pending approval, in the old list
    expect(result.current.waiting).toEqual([]);
  });

  it("an agent's own chat that lives in the core is that chat, not an older one", async () => {
    arrange({ enabled: true, coreOn: true, chats: [rec({ id: "own-1", agentDefault: true, legacyAgentId: "a1" })] });
    const { result } = renderHook(() => useChatList(), { wrapper: wrap() });
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect([...result.current.today, ...result.current.earlier].map((e) => e.key)).toEqual(["chat:own-1"]);
    expect(result.current.olderCount).toBe(2); // Rex and the group; Nova is shown
  });

  it("shows nothing (not the old list for a moment) until the record has answered", async () => {
    let answer: (v: unknown) => void = () => {};
    arrange(new Promise((r) => { answer = r; }));
    const { result } = renderHook(() => useChatList(), { wrapper: wrap() });
    await new Promise((r) => setTimeout(r, 50));
    expect(result.current.loaded).toBe(false);
    expect([...result.current.waiting, ...result.current.today, ...result.current.earlier]).toEqual([]);
    answer({ enabled: true, coreOn: true, chats: [rec({})] });
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current.today.length + result.current.earlier.length).toBe(1);
  });
});

describe("useChatList — the core is not running (another installation)", () => {
  it("is the list as before: agents, groups, and nothing counted as older", async () => {
    arrange({ enabled: true, coreOn: false, chats: [rec({ core: false })] });
    const { result } = renderHook(() => useChatList(), { wrapper: wrap() });
    await waitFor(() => expect(result.current.loaded).toBe(true));
    const keys = [...result.current.waiting, ...result.current.today, ...result.current.earlier].map((e) => e.key).sort();
    expect(keys).toEqual(["agent:a1", "agent:a2", "chat:c-1", "group:g1"]);
    expect(result.current.coreOn).toBe(false);
    expect(result.current.olderWaiting).toBe(0);
  });
});
