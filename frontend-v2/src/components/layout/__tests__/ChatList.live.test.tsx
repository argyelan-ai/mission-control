/**
 * The live line under a row's title: what the agent really does now.
 * Pins: one line per working row, the step in words, the row's name and state
 * label do not change with the step, "waiting for you" has no line, a quiet
 * row is not drawn again when the answer did not change.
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

describe("chat list live line", () => {
  it("says the step in words under the title of a working row, and nothing under the others", async () => {
    wrap();
    await flush();
    const row = rowOf("agent:a1");
    expect(within(row).getByTestId("chat-live-text")).toHaveTextContent("Reads prices.csv");
    expect(within(rowOf("agent:a2")).queryByTestId("chat-live-text")).toBeNull();
  });

  it("is hidden from screen readers; the row keeps its name and its state label when the step changes", async () => {
    wrap();
    await flush();
    const row = rowOf("agent:a1");
    expect(within(row).getByTestId("chat-live")).toHaveAttribute("aria-hidden", "true");
    const label = within(row).getByTestId("chat-row-working");
    const name = within(row).getByText("Recipe rework");
    api.live = { chats: [live({ step: { kind: "execute", target: null } })] };
    await again();
    await waitFor(() => expect(within(row).getByTestId("chat-live-text")).toHaveTextContent("Runs a command"));
    expect(within(row).getByTestId("chat-row-working")).toBe(label);
    expect(within(row).getByText("Recipe rework")).toBe(name);
  });

  it("says working once when no step is known: the second line stays the quiet one", async () => {
    api.live = { chats: [live({ step: null })] };
    wrap();
    await flush();
    const row = rowOf("agent:a1");
    expect(within(row).getByTestId("chat-row-working")).toHaveTextContent(/^working$/);
    expect(within(row).queryByTestId("chat-live-text")).toBeNull();
    expect(row.textContent!.match(/working|works/gi)).toHaveLength(1);
  });

  it("says compacting in the place of working, once", async () => {
    api.live = { chats: [live({ step: { kind: "compact", target: null } })] };
    wrap();
    await flush();
    const row = rowOf("agent:a1");
    expect(within(row).getByTestId("chat-row-working")).toHaveTextContent(/^compacting$/);
    expect(within(row).queryByTestId("chat-live-text")).toBeNull();
    expect(row.textContent!.match(/compacting/gi)).toHaveLength(1);
    expect(row).not.toHaveTextContent(/working|Works/);
  });

  it("names a command by its kind alone", async () => {
    api.live = { chats: [live({ step: { kind: "execute", target: "curl -H 'X: secret'" } })] };
    wrap();
    await flush();
    const text = within(rowOf("agent:a1")).getByTestId("chat-live-text").textContent;
    expect(text).toBe("Runs a command");
  });

  it("gives a row that waits for you no line, also when the server names a step", async () => {
    api.live = { chats: [live({ chatId: "c3", agentId: "a3" })] };
    wrap();
    await flush();
    expect(within(rowOf("agent:a3")).queryByTestId("chat-live-text")).toBeNull();
  });

  it("gives a further chat its own line, joined by the chat id", async () => {
    sections.value = {
      ...sections.value,
      today: [entry("agent:a1", "Recipe rework", "idle"), entry("chat:c9", "Recipe rework", "idle", { id: "a1", chatId: "c9" })],
      waiting: [],
    };
    api.live = { chats: [live({ chatId: "c9", main: false, step: { kind: "think", target: null } })] };
    wrap();
    await flush();
    expect(within(rowOf("chat:c9")).getByTestId("chat-live-text")).toHaveTextContent("Thinks");
    expect(within(rowOf("agent:a1")).queryByTestId("chat-live-text")).toBeNull();
  });

  it("an answer that says the same does not draw the list again", async () => {
    wrap();
    await flush();
    const rows = ["agent:a1", "agent:a2", "agent:a3"].map(rowOf);
    const text = within(rows[0]).getByTestId("chat-live-text");
    api.liveChats.mockClear();
    api.live = { chats: [live()] };
    await again();
    expect(api.liveChats).toHaveBeenCalledTimes(1);
    expect(["agent:a1", "agent:a2", "agent:a3"].map(rowOf)).toEqual(rows);
    expect(within(rowOf("agent:a1")).getByTestId("chat-live-text")).toBe(text);
  });

  it("only the row whose step changed is drawn again", async () => {
    wrap();
    await flush();
    const quiet = rowOf("agent:a2");
    const html = quiet.innerHTML;
    api.live = { chats: [live({ step: { kind: "search", target: null } })] };
    await again();
    await waitFor(() => expect(within(rowOf("agent:a1")).getByTestId("chat-live-text")).toHaveTextContent("Searches"));
    expect(rowOf("agent:a2")).toBe(quiet);
    expect(quiet.innerHTML).toBe(html);
  });

  it("a row whose answer did not change is not rendered again", async () => {
    wrap();
    await flush();
    const quiet = () => drawn.lines.filter((l) => l === undefined).length;
    const before = quiet();
    api.live = { chats: [live({ step: { kind: "search", target: null } })] };
    await again();
    await waitFor(() => expect(within(rowOf("agent:a1")).getByTestId("chat-live-text")).toHaveTextContent("Searches"));
    // the quiet rows (a2, a3) were not drawn again for a1's new step
    expect(quiet()).toBe(before);
  });

  it("a failing question leaves the list as it was", async () => {
    api.liveChats.mockRejectedValue(new Error("API 500"));
    wrap();
    await flush();
    expect(rowOf("agent:a1")).toBeTruthy();
    expect(within(rowOf("agent:a1")).queryByTestId("chat-live-text")).toBeNull();
  });
});

describe("words and movement", () => {
  const catalog = (lang: string) => JSON.parse(readFileSync(resolve(__dirname, `../../../../messages/${lang}.json`), "utf8")).conversation.doing as Record<string, string>;
  const placeholders = (s: string) => [...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();

  it("has the same words in German as in English, with the same placeholders", () => {
    const en = catalog("en"), de = catalog("de");
    expect(Object.keys(de).sort()).toEqual(Object.keys(en).sort());
    for (const key of Object.keys(en)) expect(placeholders(de[key])).toEqual(placeholders(en[key]));
    expect(de.readNamed).toBe("Liest {name}");
    expect(de.works).toBe("Arbeitet");
  });

  it("stands still with reduced motion", () => {
    const css = readFileSync(resolve(__dirname, "../../../styles/globals.css"), "utf8");
    const reduced = css.slice(css.indexOf("@media (prefers-reduced-motion: reduce)", css.indexOf(".live-step")));
    expect(reduced.slice(0, reduced.indexOf("\n}\n"))).toMatch(/\.live-sign > svg, \.live-step \{ animation: none; \}/);
  });

  it("polls quickly only while something works", () => {
    expect([LIVE_BUSY_MS, LIVE_QUIET_MS]).toEqual([2000, 10000]);
  });
});
