import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, answer, said, thought, turn } from "@/lib/chatCore/__tests__/fakeServer";
import { Refused, type Transport } from "@/lib/chatCore/transport";
import type { EntryEvent } from "@/lib/chatCore/types";
import { ConversationView } from "../ConversationView";

/** Who sends sees what was sent; whoever only reads is never pulled away. */
let server: FakeServer;
let over: Partial<Transport>;
vi.mock("@/lib/chatCore/transport", async (original) => ({ ...(await original<object>()), httpTransport: () => server.transport(over) }));

const SCREEN = 600;
let height: number;
let top: number;
let grown: (() => void)[];
/** Where the header of the last turn stands in the content. */
let headAt: number;

beforeEach(() => {
  vi.useFakeTimers();
  [height, top, headAt, grown] = [3000, 0, 2800, []];
  vi.stubGlobal("ResizeObserver", class {
    constructor(private readonly told: () => void) { grown.push(told); }
    observe() {}
    disconnect() { grown = grown.filter((x) => x !== this.told); }
  });
  const box = (el: Element) => el.hasAttribute("data-scroller");
  vi.spyOn(Element.prototype, "scrollHeight", "get").mockImplementation(function (this: Element) { return box(this) ? height : 0; });
  vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(function (this: Element) { return box(this) ? SCREEN : 0; });
  vi.spyOn(Element.prototype, "scrollTop", "get").mockImplementation(function (this: Element) { return box(this) ? top : 0; });
  vi.spyOn(Element.prototype, "scrollTop", "set").mockImplementation(function (this: Element, to: number) { if (box(this)) top = Math.max(0, Math.min(to, height - SCREEN)); });
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    const at = box(this) ? 0 : this.closest("section[data-turn]") && this.tagName === "BUTTON" ? headAt - top : -top;
    return { top: at, bottom: at + 40, left: 0, right: 0, width: 0, height: 40, x: 0, y: at, toJSON: () => ({}) };
  });
  window.localStorage.clear();
  server = new FakeServer();
  server.tellsState = true;
  over = {};
  server.write("m", said("go", "x"));
  server.write("t", turn("ended", { message: "x" }), { turn: "T" });
  server.write("s", thought("a step"), { turn: "T" });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const tick = (ms = 50) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async () => {
  render(<NextIntlClientProvider locale="en" messages={en}><ConversationView chatId="c" /></NextIntlClientProvider>);
  await tick();
};
const end = () => height - SCREEN;
const scrollTo = async (to: number) => {
  top = to;
  fireEvent.scroll(document.querySelector("[data-scroller]")!);
  await tick();
};
const grow = async (by: number) => {
  height += by;
  act(() => grown.forEach((told) => told()));
  await tick();
};
const send = async (text: string) => {
  fireEvent.change(screen.getByRole("textbox", { name: en.conversation.composer.placeholder }), { target: { value: text } });
  await tick();
  fireEvent.click(screen.getByRole("button", { name: en.conversation.composer.send }));
  await tick();
};

it("sending goes to the end, and stays there while the answer comes", async () => {
  await show();
  await scrollTo(1000);
  await send("mine");
  expect(top).toBe(end());
  expect(screen.queryByRole("button", { name: en.conversation.toEnd })).toBeNull();
  await grow(300);
  expect(top).toBe(end());
});

it("a message that fails is in sight, and trying again brings it to the end", async () => {
  over = { send: async () => { throw new Refused(409, "queue_full"); } };
  await show();
  await scrollTo(1000);
  await send("mine");
  expect(top).toBe(end());
  await act(async () => void server.write("later", said("from elsewhere", "y")));
  await tick();
  await scrollTo(1000);
  fireEvent.click(screen.getByRole("button", { name: en.conversation.message.retry }));
  await tick();
  expect(top).toBe(end());
  expect([...document.querySelectorAll("article")].at(-1)).toHaveTextContent("mine");
});

it("trying a message again that the server has goes to the end too", async () => {
  server.write("t", turn("ended", { message: "x", reason: "error", code: "restarted" }), { turn: "T" });
  await show();
  await scrollTo(1000);
  const again = screen.queryAllByRole("button", { name: en.conversation.message.retry })[0];
  expect(again).toBeDefined();
  fireEvent.click(again);
  await tick();
  expect(top).toBe(end());
});

it("what others add never pulls a reader away: the agent, or one's own words from another device", async () => {
  await show();
  await scrollTo(1000);
  await act(async () => void server.write("o", said("from my phone", "y")));
  await grow(200);
  expect(top).toBe(1000);
});

it("opening the lowest steps keeps them in place, and what comes then is followed as long as they stay in sight", async () => {
  await show();
  const before = top;
  expect(before).toBe(end());
  const head = document.querySelector("section[data-turn] button")!;
  height += 100;
  fireEvent.click(head);
  await tick();
  expect(top).toBe(before);
  await grow(0);
  expect(top).toBe(before);
  // The header stands 400 px under the edge: 150 more leave it in sight.
  height += 50;
  await act(async () => void server.write("a", answer("more"), { turn: "T" }));
  await tick(); // drawn first, measured then, as in a browser
  await grow(0);
  expect(top).toBe(end());
});

it("opened steps that would leave the screen are not taken from the reader", async () => {
  await show();
  const before = top;
  height += 100;
  fireEvent.click(document.querySelector("section[data-turn] button")!);
  await tick();
  await grow(900);
  expect(top).toBe(before);
});

it("opened further up while reading, nothing follows", async () => {
  await show();
  await scrollTo(1000);
  height += 100;
  fireEvent.click(document.querySelector("section[data-turn] button")!);
  await tick();
  await grow(50);
  expect(top).toBe(1000);
});

it("a scroll after opening is the reader's: nothing follows any more", async () => {
  await show();
  height += 100;
  fireEvent.click(document.querySelector("section[data-turn] button")!);
  await tick();
  await scrollTo(top - 60);
  const at = top;
  await grow(50);
  expect(top).toBe(at);
});

it("an answer written into the field is sent by the operator too", async () => {
  server.write("t2", turn("running", { message: "x" }), { turn: "T2" });
  server.write("q", { kind: "request", type: "question", status: "open", message: "Which one?", schema: { type: "object", properties: { name: { type: "string" } }, required: ["name"] } } as EntryEvent, { turn: "T2" });
  await show();
  await scrollTo(1000);
  fireEvent.change(screen.getByRole("textbox", { name: en.conversation.composer.answer }), { target: { value: "that one" } });
  await tick();
  fireEvent.click(screen.getByRole("button", { name: en.conversation.composer.send }));
  await tick();
  expect(top).toBe(end());
});
