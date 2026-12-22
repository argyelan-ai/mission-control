/**
 * The rules of the view that must not break quietly. What it looks like and
 * the whole click paths are checked in a browser: scripts/chat-dev/check.mjs.
 */
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, answer, command, said, stamp, state, thought, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  server = new FakeServer();
  transport = server.transport();
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async () => {
  render(<NextIntlClientProvider locale="en" messages={en}><ConversationView chatId="c" /></NextIntlClientProvider>);
  await tick();
};
const field = () => screen.getByRole("textbox", { name: en.conversation.composer.placeholder });
const button = (name: string | RegExp) => screen.queryByRole("button", { name });

describe("the chain", () => {
  beforeEach(() => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    server.write("1", thought("I look first"), { turn: "T" });
    server.write("2", command("make", "running"), { turn: "T" });
  });

  it("is open while the turn runs, also when the answer is there, and folds with its end only", async () => {
    await show();
    server.write("a", answer("All done."), { turn: "T" });
    await tick();
    expect(screen.getByText("I look first")).toBeInTheDocument();
    server.write("t", turn("ended"));
    await tick();
    expect(screen.queryByText("I look first")).toBeNull();
    fireEvent.click(button(/^Worked for 8 sec/)!);
    expect(screen.getByText("I look first")).toBeInTheDocument();
  });

  it("a stopped turn leaves nothing that looks alive, however its helper's entry stands", async () => {
    server.write("2", command("start", "running", { tool_kind: "other", helpers: [{ id: "H", status: "running" }] }));
    server.write("t", turn("ended", { reason: "cancelled" }));
    await show();
    fireEvent.click(button(/^Stopped after/)!);
    expect(document.querySelectorAll(".ui-spin, .ui-ping, [data-status=running]")).toHaveLength(0);
    expect(screen.queryByText(/working/i)).toBeNull();
    expect(button("Stop")).toBeNull();
  });

  it("says when nobody has heard of the agent, and claims neither working nor done", async () => {
    server.state = state(1, { working: "unknown", canStop: "unknown" });
    await show();
    expect(button(/No word from the agent/)).toBeInTheDocument();
    expect(document.querySelectorAll(".ui-spin")).toHaveLength(0);
    expect(button("Stop")).toBeEnabled();
  });

  it("a tap beside a row opens the nearest one that opens, never a further one", async () => {
    server.write("3", command("second", "done"), { turn: "T" });
    await show();
    const rows = [...document.querySelectorAll<HTMLElement>("button[data-opens]")];
    rows.forEach((r, i) => (r.getBoundingClientRect = () => ({ top: 100 + i * 28, height: 28 }) as DOMRect));
    const chain = rows[0].closest("ol")!;
    const open = () => rows.map((r) => r.getAttribute("aria-expanded"));
    fireEvent.click(chain, { clientY: 94 }); // on the text above
    expect(open()).toEqual(["true", "false"]);
    fireEvent.click(chain, { clientY: 160 }); // below the last
    expect(open()).toEqual(["true", "true"]);
    fireEvent.click(chain, { clientY: 40 }); // too far from any
    expect(open()).toEqual(["true", "true"]);
  });

  it("a failed command is red and never green", async () => {
    server.write("2", command("make", "failed", { exit_code: 2, result: "no rule" }));
    await show();
    const row = document.querySelector('[data-step="command"]')!;
    expect(row).toHaveTextContent("failed · code 2");
    expect(row.innerHTML).not.toContain("text-ui-ok");
  });

  it("nothing moves and no clock runs without a connection", async () => {
    await show();
    expect(document.querySelectorAll(".ui-spin").length).toBeGreaterThan(0);
    server.reachable = false;
    act(() => server.cut());
    await tick(4_000);
    expect(document.querySelectorAll(".ui-spin")).toHaveLength(0);
    expect(screen.getByText(/^No connection · as of \d\d:\d\d$/)).toBeInTheDocument();
    expect(screen.queryByText(/keeps working/)).toBeNull();
    expect(screen.queryByText(/Working ·/)).toBeNull();
  });
});

describe("the field", () => {
  it("offers stop while the turn runs, send once something is typed, stop again when it is empty", async () => {
    server.write("t", turn("running"), { turn: "T" });
    await show();
    expect(button("Stop")).toBeEnabled();
    fireEvent.change(field(), { target: { value: "and this" } });
    expect(button("Stop")).toBeNull();
    expect(button("Send")).toBeEnabled();
    fireEvent.change(field(), { target: { value: "  " } });
    expect(button("Stop")).toBeEnabled();
  });

  it("offers stop when the answer is finished and only a helper works on", async () => {
    server.write("t", turn("ended"), { turn: "T" });
    server.state = state(1, { working: "yes", background: { running: 2, steps: [] } });
    await show();
    expect(button("Stop")).toBeEnabled();
    expect(screen.getByText("Answer finished · 2 helpers still working")).toBeInTheDocument();
  });

  it("Enter sends, Shift+Enter and the end of an IME word do not", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send });
    await show();
    fireEvent.change(field(), { target: { value: "hi" } });
    fireEvent.keyDown(field(), { key: "Enter", shiftKey: true });
    fireEvent.keyDown(field(), { key: "Enter", isComposing: true });
    expect(send).not.toHaveBeenCalled();
    fireEvent.keyDown(field(), { key: "Enter" });
    fireEvent.keyDown(field(), { key: "Enter" });
    expect(send).toHaveBeenCalledTimes(1);
    expect(field()).toHaveValue("");
  });

  it("shows model and effort only as confirmed, and nothing for unknown", async () => {
    server.write("m", said("go", "x"));
    server.state = state(1, { model: { confirmed: "Some Model" }, effort: { requested: "max", confirmed: null }, context: null });
    await show();
    expect(screen.getByText(/Some Model/)).toBeInTheDocument();
    expect(screen.queryByText(en.common.effortLevel.max)).toBeNull();
    expect(screen.queryByText(/%/)).toBeNull();
  });
});

it("a chat without a title: the translated word, and nothing before it is loaded", async () => {
  await show();
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("New chat");
  server.write("m", said("go", "x"));
  await tick();
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(/^Chat$/);
});

it("a stop nobody could confirm can be tried again on the spot, also with text in the field", async () => {
  const cancel = vi.fn(async () => {});
  transport = server.transport({ cancel });
  server.state = state(1, { working: "unknown", canStop: "unknown", lastStop: { turn: "T", outcome: "incomplete", at: "a" } });
  await show();
  fireEvent.change(field(), { target: { value: "typed" } });
  fireEvent.click(button("Stop again")!);
  await tick();
  expect(cancel).toHaveBeenCalledTimes(1);
  expect(button("Stopping …")).toBeDisabled();
});

describe("try again", () => {
  it("stands at the operator's message, never at the answer", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x", reason: "error", code: "provider_error" }), { turn: "T" });
    server.write("a", answer("Half an ans"), { turn: "T" });
    await show();
    const message = document.querySelector("article")!;
    expect(within(message as HTMLElement).getByRole("button", { name: "Try again" })).toBeEnabled();
    expect(message).toHaveTextContent("Answer interrupted · the provider reported an error");
    expect(screen.getAllByRole("button", { name: "Try again" })).toHaveLength(1);
  });

  it("the same id after a broken turn, a new one after an empty answer", async () => {
    const ids: string[] = [];
    transport = server.transport({ send: async (m) => {
      ids.push(m.messageId);
      return { delivery: null, duplicate: false };
    } });
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x", reason: "error", code: "process_exit" }), { turn: "T" });
    await show();
    fireEvent.click(button("Try again")!);
    await tick();
    server.write("t", turn("ended", { message: "x", code: "empty_turn" }));
    await tick();
    fireEvent.click(button("Try again")!);
    await tick();
    expect(ids[0]).toBe("x");
    expect(ids[1]).toMatch(/^[0-9a-f-]{36}$/);
  });
});
