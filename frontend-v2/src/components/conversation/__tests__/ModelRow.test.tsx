/**
 * Model, effort and context under the message field: what the program
 * confirmed, what a tap does, and what is said when it does not work.
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, said, stamp, state } from "@/lib/chatCore/__tests__/fakeServer";
import { Refused, Unreachable, type Transport } from "@/lib/chatCore/transport";
import type { ChatStateDoc } from "@/lib/chatCore/types";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

const LADDER = ["off", "low", "medium", "high"];
/** As the server sends it: the program's own row of settings. */
const options = (levels = LADDER) => [{ id: "thinking", category: "thought_level", value: "medium", choices: levels.map((value) => ({ value, name: value })) }];
const doc = (rev: number, more: object = {}): ChatStateDoc =>
  state(rev, { model: { confirmed: "mc-openai/gpt-x" }, effort: { confirmed: "medium" }, options: options(), settingsFrom: "chat", ...more } as object);
const at = (confirmed: string, rev = 2, more: object = {}) => doc(rev, { effort: { confirmed }, ...more });

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  server = new FakeServer();
  server.write("m", said("go", "x"));
  server.state = doc(1);
  transport = server.transport();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async () => {
  render(<NextIntlClientProvider locale="en" messages={en}><ConversationView chatId="c" /></NextIntlClientProvider>);
  await tick();
};
const E = en.conversation.effort;
const effortButton = (level = "Medium") => screen.getByRole("button", { name: E.change.replace("{level}", level) });
const note = () => within(screen.getByRole("dialog")).getByRole("status");
const level = (name: string) => screen.getByRole("radio", { name });
const choose = async (name: string) => {
  fireEvent.click(effortButton());
  await tick();
  fireEvent.click(level(name));
  await tick();
};

describe("the model", () => {
  it("is named without its technical prefix, and the whole id stays as its title", async () => {
    await show();
    const name = screen.getByText("gpt-x");
    expect(name).toHaveAttribute("title", "mc-openai/gpt-x");
    expect(document.body).not.toHaveTextContent("mc-openai");
  });
});

describe("effort", () => {
  it("shows the levels this chat's program offers, the confirmed one marked, and sends the one that is tapped", async () => {
    const setEffort = vi.fn(async (_: string) => {});
    transport = server.transport({ setEffort });
    await show();
    fireEvent.click(effortButton());
    await tick();
    expect(screen.getAllByRole("radio").map((r) => r.textContent)).toEqual(["Off", "Low", "Medium", "High"]);
    expect(level("Medium")).toHaveAttribute("aria-checked", "true");
    expect(level("High")).toHaveAttribute("aria-checked", "false");
    fireEvent.click(level("High"));
    await tick();
    expect(setEffort.mock.calls).toEqual([["high"]]);
  });

  it("the row keeps the old value while it waits, says so, and follows the program's word", async () => {
    await show();
    await choose("High");
    expect(note()).toHaveTextContent(E.waiting.replace("{level}", "High"));
    expect(level("Medium")).toHaveAttribute("aria-checked", "true");
    expect(effortButton()).toHaveAttribute("aria-busy", "true");
    expect(screen.getAllByRole("radio").every((r) => (r as HTMLButtonElement).disabled)).toBe(true);
    act(() => server.say(at("high")));
    await tick();
    expect(screen.queryByRole("radiogroup")).toBeNull();
    expect(effortButton("High")).not.toHaveAttribute("aria-busy");
  });

  it("a refusal leaves the old value and says why in plain words", async () => {
    transport = server.transport({ setEffort: async () => { throw new Refused(409, "agent_refused"); } });
    await show();
    await choose("High");
    expect(note()).toHaveTextContent(E.failed.replace("{reason}", en.conversation.reason.agent_refused).replace("{level}", "Medium"));
    expect(level("Medium")).toHaveAttribute("aria-checked", "true");
    expect(level("High")).toBeEnabled();
  });

  it("nobody answered: nothing is claimed", async () => {
    transport = server.transport({ setEffort: async () => { throw new Unreachable(); } });
    await show();
    await choose("High");
    expect(note()).toHaveTextContent(E.failed.replace("{reason}", en.conversation.reason.no_connection).replace("{level}", "Medium"));
    expect(effortButton()).not.toHaveAttribute("aria-busy");
  });

  it("the program may take another level than the one asked for: that is what shows", async () => {
    await show();
    await choose("Off");
    act(() => server.say(at("low")));
    await tick();
    expect(note()).toHaveTextContent(E.other.replace("{got}", "Low").replace("{asked}", "Off"));
    expect(effortButton("Low")).toBeInTheDocument();
  });

  it("no word from the program in time: it is not claimed", async () => {
    await show();
    await choose("High");
    await tick(8_100);
    expect(note()).toHaveTextContent(E.slow.replace("{level}", "Medium"));
    expect(effortButton("Medium")).toBeInTheDocument();
  });

  it("while an answer runs the choice is taken and the sheet says when it counts", async () => {
    server.state = doc(1, { working: "yes" });
    const setEffort = vi.fn(async (_: string) => {});
    transport = server.transport({ setEffort });
    await show();
    fireEvent.click(effortButton());
    await tick();
    expect(document.body).toHaveTextContent(E.running);
    fireEvent.click(level("Low"));
    await tick();
    expect(setEffort).toHaveBeenCalledWith("low");
  });

  it("a chat that offers no level has no button for it", async () => {
    server.state = doc(1, { options: [] });
    await show();
    expect(screen.queryByRole("button", { name: /Effort/ })).toBeNull();
    expect(screen.getByText("Medium")).toBeInTheDocument();
  });

  it.each([["agent", "notYet"], ["paused", "locked"]] as const)("it is not chosen here when the chat is not ready (%s)", async (from, why) => {
    server.state = doc(1, from === "agent" ? { settingsFrom: "agent" } : { paused: true });
    await show();
    fireEvent.click(effortButton());
    await tick();
    expect(document.body).toHaveTextContent(E[why]);
    expect(screen.getAllByRole("radio").every((r) => (r as HTMLButtonElement).disabled)).toBe(true);
  });
});

describe("context", () => {
  const known = { used: 12_400, size: 200_000, usedPct: 6.2, at: stamp(5) };

  it("the ring opens the numbers the server has, and no more", async () => {
    server.state = doc(1, { context: known });
    await show();
    fireEvent.click(screen.getByRole("button", { name: new RegExp(en.conversation.context.aria) }));
    await tick();
    const sheet = screen.getByRole("dialog");
    expect(sheet).toHaveTextContent("12,400 tokens");
    expect(sheet).toHaveTextContent("200,000 tokens");
    expect(sheet).toHaveTextContent("187,600 tokens");
    expect(sheet).toHaveTextContent(en.conversation.context.full.replace("{pct}", "6.2%"));
    expect(within(sheet).getByRole("meter")).toHaveAttribute("aria-valuenow", "6.2");
  });

  it("a number nobody said is not made up", async () => {
    server.state = doc(1, { context: { used: 900, usedPct: null, size: null, at: null } });
    await show();
    fireEvent.click(screen.getByRole("button", { name: new RegExp(en.conversation.context.aria) }));
    await tick();
    const sheet = screen.getByRole("dialog");
    expect(sheet).toHaveTextContent(en.conversation.context.unknown);
    expect(sheet).not.toHaveTextContent(en.conversation.context.free);
    expect(sheet).not.toHaveTextContent(en.conversation.context.reported);
    expect(within(sheet).queryByRole("meter")).toBeNull();
  });

  it("nothing is shown when nothing was said", async () => {
    server.state = doc(1, { context: null });
    await show();
    expect(screen.queryByRole("button", { name: new RegExp(en.conversation.context.aria) })).toBeNull();
  });
});

