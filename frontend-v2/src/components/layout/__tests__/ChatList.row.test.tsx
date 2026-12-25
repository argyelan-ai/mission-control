/**
 * The row of the template (24.12.2026): the maker's logo tile, the title,
 * "program · model · box" below it, the time or "working" at the right; a
 * chat of the core that asks something stands in "Needs you" with how long.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { LIVE_BUSY_MS, LIVE_QUIET_MS } from "@/lib/liveStep";

const nav = vi.hoisted(() => ({ pathname: "/sessions" }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => nav.pathname,
  useSearchParams: () => new URLSearchParams(),
}));

const entry = (key: string, title: string, state: string, extra: Record<string, unknown> = {}) => ({
  key, kind: "agent", id: key.split(":")[1], title, at: new Date().toISOString(), state, href: `/sessions?agent=${key}`, ...extra,
});
const sections = vi.hoisted(() => ({
  value: { waiting: [], today: [], earlier: [], loaded: true, waitingCount: 0 } as Record<string, unknown>,
}));
vi.mock("../useChatList", async (orig) => ({
  ...(await orig<typeof import("../useChatList")>()),
  useChatList: () => sections.value,
}));

const api = vi.hoisted(() => ({
  live: { chats: [] as unknown[] },
  liveChats: vi.fn(),
  listChats: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api: { chatRecord: { liveChats: api.liveChats, listChats: api.listChats } } }));

const drawn = vi.hoisted(() => ({ lines: [] as unknown[] }));
vi.mock("../ChatLiveLine", async (orig) => {
  const real = await orig<typeof import("../ChatLiveLine")>();
  return { ChatLiveLine: (props: Parameters<typeof real.ChatLiveLine>[0]) => { drawn.lines.push(props.line); return real.ChatLiveLine(props); } };
});

import { ChatList } from "../ChatList";

const client = vi.hoisted(() => ({ current: null as null | import("@tanstack/react-query").QueryClient }));
function wrap() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.current = qc;
  return render(<QueryClientProvider client={qc}><ChatList /></QueryClientProvider>);
}
const again = () => act(async () => { await client.current!.invalidateQueries({ queryKey: ["chat-record", "live"] }); });
const rowOf = (key: string) => document.querySelector(`[data-chat="${key}"]`) as HTMLElement;
const live = (over: Record<string, unknown> = {}) => ({
  chatId: "c1", agentId: "a1", main: true, working: true, waiting: false, step: { kind: "read", target: "prices.csv" }, ...over,
});
/** The list is there and the live answer has been taken in. */
const flush = async () => {
  await waitFor(() => expect(api.liveChats).toHaveBeenCalled());
  await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
};

beforeEach(() => {
  const week = new Date().toISOString();
  sections.value = {
    waiting: [entry("agent:a3", "Needs me", "waiting")],
    today: [entry("agent:a1", "Recipe rework", "working", { at: week }), entry("agent:a2", "Cooling stand", "idle", { at: week })],
    earlier: [],
    loaded: true,
    waitingCount: 1,
  };
  api.live = { chats: [live()] };
  api.liveChats.mockReset().mockImplementation(async () => api.live);
  api.listChats.mockReset().mockResolvedValue({ chats: [], enabled: true });
});

describe("chat list row", () => {
  it("shows the maker's tile and program · model · box, the time at the right", async () => {
    sections.value = {
      waiting: [],
      today: [entry("chat:c9", "Export as CSV", "idle", { chatId: "c9", model: "org/DeepSeek-V4.1-Flash", harnessLabel: "omp", boxName: "Box A" })],
      earlier: [], loaded: true, waitingCount: 0,
    };
    api.live = { chats: [] };
    wrap();
    await flush();
    const row = rowOf("chat:c9");
    expect(within(row).getByTestId("model-tile")).toHaveAttribute("data-maker", "deepseek");
    expect(within(row).getByTestId("chat-row-meta")).toHaveTextContent("omp · DeepSeek V4.1 Flash · Box A");
    expect(within(row).queryByTestId("chat-row-working")).toBeNull();
  });

  it("an unknown model keeps a neutral tile", async () => {
    sections.value = { waiting: [], today: [entry("chat:c9", "X", "idle", { chatId: "c9", model: "own-model" })], earlier: [], loaded: true, waitingCount: 0 };
    api.live = { chats: [] };
    wrap();
    await flush();
    const tile = within(rowOf("chat:c9")).getByTestId("model-tile");
    expect(tile).toHaveAttribute("data-maker", "none");
    expect(tile.querySelector("svg")).toBeNull();
  });

  it("a working row says so at the right, with its step below", async () => {
    wrap();
    await flush();
    const row = rowOf("agent:a1");
    expect(within(row).getByTestId("chat-row-working")).toHaveTextContent("working");
    expect(within(row).getByTestId("chat-live-text")).toHaveTextContent("Reads prices.csv");
  });

  it("a core chat that asks moves to Needs you and says for how long", async () => {
    const since = new Date(Date.now() - 3 * 60_000 - 5_000).toISOString();
    sections.value = { waiting: [], today: [entry("chat:c9", "Release", "idle", { chatId: "c9" })], earlier: [], loaded: true, waitingCount: 0 };
    api.live = { chats: [live({ chatId: "c9", main: false, working: false, waiting: true, step: null, waitingSince: since })] };
    wrap();
    await waitFor(() => expect(document.querySelector('[data-testid="chat-section-waiting"]')).not.toBeNull());
    const waiting = document.querySelector('[data-testid="chat-section-waiting"]') as HTMLElement;
    expect(within(waiting).getByText("Release")).toBeInTheDocument();
    expect(within(waiting).getByTestId("chat-row-needs")).toHaveTextContent("Agent needs you · 3 min");
    expect(within(waiting).getByTestId("chat-section-count")).toHaveTextContent("1");
    expect(document.querySelector('[data-testid="chat-section-today"]')).toBeNull();
  });
});
