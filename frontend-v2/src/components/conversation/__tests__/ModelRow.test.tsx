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
const dialog = () => within(screen.getByRole("dialog"));
const slider = () => dialog().getByRole("slider");
/** The word under a stop: tapping it is a whole choice. */
const level = (name: string) => dialog().getByText(name, { selector: "button" });
const stands = (name: string) => expect(slider()).toHaveAttribute("aria-valuetext", name);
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
    expect(dialog().getAllByText(/^(Off|Low|Medium|High)$/, { selector: "button" }).map((r) => r.textContent)).toEqual(["Off", "Low", "Medium", "High"]);
    stands("Medium");
    fireEvent.click(level("High"));
    await tick();
    expect(setEffort.mock.calls).toEqual([["high"]]);
  });

  it("the row keeps the old value while it waits, says so, and follows the program's word", async () => {
    await show();
    await choose("High");
    expect(note()).toHaveTextContent(E.waiting.replace("{level}", "High"));
    expect(effortButton()).toHaveAttribute("aria-busy", "true");
    expect(slider()).toBeDisabled();
    act(() => server.say(at("high")));
    await tick();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(effortButton("High")).not.toHaveAttribute("aria-busy");
  });

  it("a refusal leaves the old value and says why in plain words", async () => {
    transport = server.transport({ setEffort: async () => { throw new Refused(409, "agent_refused"); } });
    await show();
    await choose("High");
    expect(note()).toHaveTextContent(E.failed.replace("{reason}", en.conversation.reason.agent_refused).replace("{level}", "Medium"));
    stands("Medium"); // it went back
    expect(slider()).toBeEnabled();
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

  it("a sheet that was closed meanwhile stays closed when no word comes", async () => {
    await show();
    await choose("High");
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await tick();
    expect(screen.queryByRole("dialog")).toBeNull();
    await tick(8_100);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(effortButton("Medium")).not.toHaveAttribute("aria-busy");
  });

  it("two taps before the next drawing are one choice", async () => {
    const setEffort = vi.fn(async (_: string) => {});
    transport = server.transport({ setEffort });
    await show();
    fireEvent.click(effortButton());
    await tick();
    act(() => {
      screen.getByText("High").click();
      screen.getByText("Low").click();
    });
    await tick();
    expect(setEffort.mock.calls).toEqual([["high"]]);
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

  it("a chat that offers no level has no slider, and says so in one sentence", async () => {
    server.state = doc(1, { options: [] });
    await show();
    fireEvent.click(effortButton());
    await tick();
    expect(screen.queryByRole("slider")).toBeNull();
    expect(screen.getByRole("dialog")).toHaveTextContent(E.unknownLevels);
  });

  it("dragging sends nothing until the grip is let go, and only the end counts", async () => {
    const setEffort = vi.fn(async (_: string) => {});
    transport = server.transport({ setEffort });
    await show();
    fireEvent.click(effortButton());
    await tick();
    fireEvent.input(slider(), { target: { value: "3" } });
    fireEvent.input(slider(), { target: { value: "1" } });
    fireEvent.input(slider(), { target: { value: "0" } });
    stands("Off");
    expect(setEffort).not.toHaveBeenCalled();
    fireEvent.pointerUp(slider());
    await tick();
    expect(setEffort.mock.calls).toEqual([["off"]]);
  });

  it("a browser that reports the tap after the finger is lifted sends it too, once", async () => {
    const setEffort = vi.fn(async (_: string) => {});
    transport = server.transport({ setEffort });
    await show();
    fireEvent.click(effortButton());
    await tick();
    fireEvent.pointerUp(slider());
    fireEvent.input(slider(), { target: { value: "0" } });
    slider().dispatchEvent(new Event("change", { bubbles: true }));
    await tick();
    expect(setEffort.mock.calls).toEqual([["off"]]);
  });

  it("an arrow key counts when it is released", async () => {
    const setEffort = vi.fn(async (_: string) => {});
    transport = server.transport({ setEffort });
    await show();
    fireEvent.click(effortButton());
    await tick();
    fireEvent.keyDown(slider(), { key: "ArrowRight" });
    fireEvent.input(slider(), { target: { value: "3" } });
    slider().dispatchEvent(new Event("change", { bubbles: true }));
    expect(setEffort).not.toHaveBeenCalled();
    fireEvent.keyUp(slider(), { key: "ArrowRight" });
    await tick();
    expect(setEffort.mock.calls).toEqual([["high"]]);
  });

  it.each([[["low", "high"]], [["low", "medium", "high", "max", "xhigh"]]])("only the levels the program reports are stops: %j", async (ladder) => {
    server.state = doc(1, { options: options(ladder), effort: { confirmed: ladder[0] } });
    await show();
    fireEvent.click(screen.getByRole("button", { name: /^Effort .*change$/ }));
    await tick();
    expect(slider()).toHaveAttribute("max", String(ladder.length - 1));
  });

  it.each([["agent", "notYet"], ["paused", "locked"]] as const)("it is not chosen here when the chat is not ready (%s)", async (from, why) => {
    server.state = doc(1, from === "agent" ? { settingsFrom: "agent" } : { paused: true });
    await show();
    fireEvent.click(effortButton());
    await tick();
    expect(document.body).toHaveTextContent(E[why]);
    expect(slider()).toBeDisabled();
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

