import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, answer, said, state, thought, turn } from "@/lib/chatCore/__tests__/fakeServer";
import { Refused, type Transport } from "@/lib/chatCore/transport";
import type { EntryEvent } from "@/lib/chatCore/types";
import { ConversationView } from "../ConversationView";

/** Who sends sees what was sent; whoever only reads is never pulled away. */
let server: FakeServer;
let over: Partial<Transport>;
vi.mock("@/lib/chatCore/transport", async (original) => ({ ...(await original<object>()), httpTransport: () => server.transport(over) }));

const SCREEN = 600;
/** The room of the conversation: the field and the line above it take from it. */
let room: number;
let height: number;
let top: number;
let grown: (() => void)[];
/** Where the header of the last turn stands in the content. */
let headAt: number;

beforeEach(() => {
  vi.useFakeTimers();
  [height, top, headAt, grown, room] = [3000, 0, 2800, [], SCREEN];
  vi.stubGlobal("ResizeObserver", class {
    constructor(private readonly told: () => void) { grown.push(told); }
    observe() {}
    disconnect() { grown = grown.filter((x) => x !== this.told); }
  });
  const box = (el: Element) => el.hasAttribute("data-scroller");
  vi.spyOn(Element.prototype, "scrollHeight", "get").mockImplementation(function (this: Element) { return box(this) ? height : 0; });
  vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(function (this: Element) { return box(this) ? room : this.hasAttribute("data-conversation") ? SCREEN + 230 : 0; });
  vi.spyOn(Element.prototype, "scrollTop", "get").mockImplementation(function (this: Element) { return box(this) ? top : 0; });
  vi.spyOn(Element.prototype, "scrollTop", "set").mockImplementation(function (this: Element, to: number) { if (box(this)) top = Math.max(0, Math.min(to, height - room)); });
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    const at = box(this) ? 0 : this.closest("[data-waits]") ? headAt + [...document.querySelectorAll("[data-waits]")].indexOf(this.closest("[data-waits]")!) * 100 - top : (this.closest("section[data-turn]") && this.tagName === "BUTTON") ? headAt - top : -top;
    return { top: at, bottom: at + (box(this) ? room : 40), left: 0, right: 0, width: 0, height: 40, x: 0, y: at, toJSON: () => ({}) };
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
const end = () => height - room;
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

/** A scroll event of the browser, without anything else before the next frame. */
const event = () => fireEvent.scroll(document.querySelector("[data-scroller]")!);

describe("the way to the end out of a view that still glides", () => {
  const scroller = () => document.querySelector<HTMLElement>("[data-scroller]")!;
  /** As iOS does it: after a flick every frame writes its own place over whatever was
   *  set, until the box cannot scroll. */
  const flick = async (from: number) => {
    fireEvent.touchMove(scroller());
    await scrollTo(from);
    let at = from;
    const step = () => {
      if (scroller().style.overflowY === "hidden") return;
      at -= 20;
      top = at;
      fireEvent.scroll(scroller());
      requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  };
  const toEnd = () => fireEvent.click(screen.getByRole("button", { name: en.conversation.toEnd }));

  it("one tap stops the glide, goes to the end and stays there", async () => {
    await show();
    await flick(1500);
    await tick(100);
    expect(top).toBeLessThan(1500);
    toEnd();
    // Longer than the jump holds the end: the glide itself has to be over.
    await tick(1000);
    expect(top).toBe(end());
    expect(screen.queryByRole("button", { name: en.conversation.toEnd })).toBeNull();
    await grow(200);
    expect(top).toBe(end());
  });

  it("the box can scroll again right after", async () => {
    await show();
    await scrollTo(1000);
    toEnd();
    expect(scroller().style.overflowY).toBe("hidden");
    await tick(100);
    expect(scroller().style.overflowY).toBe("");
  });

  it("a last piece of the glide that comes after the tap does not count as going up", async () => {
    await show();
    fireEvent.touchMove(scroller());
    await scrollTo(1500);
    toEnd();
    await scrollTo(1480);
    expect(top).toBe(end());
  });

  it("a new finger right after the jump is the reader again", async () => {
    await show();
    await scrollTo(1000);
    toEnd();
    await tick(100);
    fireEvent.touchMove(scroller());
    await scrollTo(1800);
    expect(top).toBe(1800);
    await grow(100);
    expect(top).toBe(1800);
  });
});

describe("just after a jump to the end", () => {
  const scroller = () => document.querySelector<HTMLElement>("[data-scroller]")!;
  const jump = async () => {
    await show();
    await scrollTo(1000);
    fireEvent.click(screen.getByRole("button", { name: en.conversation.toEnd }));
  };

  it("what is left of a glide after the two frames is brought back, and only for a moment", async () => {
    await jump();
    await tick(100);
    expect(scroller().style.overflowY).toBe("");
    await scrollTo(2100);
    expect(top).toBe(end());
    await tick(600);
    await scrollTo(1500);
    expect(top).toBe(1500);
  });

  it("a finger that only taps ends it: what then moves the view is not taken back", async () => {
    await jump();
    await tick(100);
    fireEvent.pointerDown(document.querySelector("section[data-turn] button")!, { pointerId: 1, pointerType: "touch" });
    await scrollTo(1900);
    expect(top).toBe(1900);
  });

  it("a finger in the two frames without scrolling gets the scroller back at once", async () => {
    await jump();
    expect(scroller().style.overflowY).toBe("hidden");
    fireEvent.touchMove(scroller());
    expect(scroller().style.overflowY).toBe("");
    await scrollTo(1700);
    await tick(100);
    expect(top).toBe(1700);
  });

  it("a row opened by keyboard keeps its place", async () => {
    await jump();
    height += 100;
    const before = top;
    fireEvent.click(document.querySelector("section[data-turn] button")!);
    fireEvent.scroll(scroller());
    await tick();
    expect(top).toBe(before);
  });
});

describe("what the browser moves is not the reader", () => {
  it("the field is measured and the answer grows before the scroll event: it goes on following", async () => {
    await show();
    room = 686;
    top = end(); // the box was higher for a moment, so there was less to scroll
    room = 654;
    height += 49;
    event();
    await grow(0);
    expect(top).toBe(end());
    await grow(200);
    expect(top).toBe(end());
    expect(screen.queryByRole("button", { name: en.conversation.toEnd })).toBeNull();
  });

  it("the room changes for good and comes back in the same moment: also nobody's hand", async () => {
    await show();
    top = end() - 48;
    room -= 32;
    event();
    expect(top).toBe(end());
  });

  it.each([
    ["the wheel", (el: Element) => fireEvent.wheel(el, { deltaY: -80 })],
    ["a finger", (el: Element) => fireEvent.touchMove(el)],
    ["a key", (el: Element) => fireEvent.keyDown(el, { key: "PageUp" })],
    ["the bar at the side", (el: Element) => fireEvent.pointerDown(el)],
  ])("a reader who goes up while the answer grows is let go: %s", async (_, by) => {
    await show();
    by(document.querySelector("[data-scroller]")!);
    top -= 60;
    height += 20;
    event();
    await grow(100);
    expect(top).toBe(3000 - SCREEN - 60);
  });

  it.each([
    ["a tap on something in it", () => fireEvent.pointerDown(document.querySelector("article")!)],
    ["a key that does not scroll", () => fireEvent.keyDown(document.querySelector("article")!, { key: "Enter" })],
    ["a mouse that only passes", () => fireEvent.pointerMove(document.querySelector("article")!)],
  ])("no hand on it: %s", async (_, by) => {
    await show();
    by();
    top -= 60;
    height += 20;
    event();
    fireEvent.pointerUp(window);
    await tick(500);
    expect(top).toBe(end());
  });

  it.each([
    ["of the window", () => window.dispatchEvent(new Event("resize"))],
    ["of what is in sight above the keyboard", () => window.visualViewport!.dispatchEvent(new Event("resize"))],
  ])("the keyboard goes, a full field takes its room, and the answer grows: it goes on following: the size changes %s", async (_, resize) => {
    vi.stubGlobal("visualViewport", new EventTarget());
    room = 250;
    await show();
    act(() => void resize());
    top -= 380; // all of its room was free for a moment
    room = 280;
    height += 20;
    event();
    expect(top).toBe(end());
    await grow(100);
    expect(top).toBe(end());
  });

  it("the room has become larger, and the way up is no longer than that: nobody's hand", async () => {
    await show();
    room += 200;
    top -= 200;
    height += 20;
    event();
    expect(top).toBe(end());
  });

  it("a finger that goes up while the keyboard goes is the reader", async () => {
    await show();
    act(() => void window.dispatchEvent(new Event("resize")));
    fireEvent.touchMove(document.querySelector("[data-scroller]")!);
    top -= 300;
    height += 20;
    event();
    await grow(100);
    expect(top).toBe(3000 - SCREEN - 300);
  });

  it("nothing has changed its size: then it was the reader, however it was done", async () => {
    await show();
    top -= 60; // a search in the page, a screen reader
    event();
    await grow(100);
    expect(top).toBe(3000 - SCREEN - 60);
  });

  it("whoever goes up with Tab keeps what has the focus in sight, also while it grows", async () => {
    await show();
    act(() => document.querySelector<HTMLElement>("section[data-turn] button")!.focus());
    top -= 60;
    height += 20;
    event();
    await grow(100);
    expect(top).toBe(3000 - SCREEN - 60);
  });

  it("a focus that only came with a tap is no way up", async () => {
    await show();
    const row = document.querySelector<HTMLElement>("section[data-turn] button")!;
    fireEvent.pointerDown(row);
    act(() => row.focus());
    top -= 60;
    height += 20;
    event();
    fireEvent.pointerUp(row);
    await tick(500);
    expect(top).toBe(end());
  });

  it("found by a search of the browser, a few lines up: nothing tells of it but the way", async () => {
    await show();
    top -= 150;
    height += 20;
    event();
    await grow(100);
    expect(top).toBe(3000 - SCREEN - 150);
  });

  it("a long way up is the reader as well, also while it grows", async () => {
    await show();
    top -= 900;
    height += 20;
    event();
    await grow(100);
    expect(top).toBe(3000 - SCREEN - 900);
  });
});

it("measuring the field does not change the room of the conversation", async () => {
  await show();
  const field = screen.getByRole("textbox", { name: en.conversation.composer.placeholder });
  const held: string[] = [];
  vi.spyOn(field, "scrollHeight", "get").mockImplementation(() => (held.push(`${field.style.height}/${field.parentElement!.style.minHeight}`), 48));
  vi.spyOn(field.parentElement!, "offsetHeight", "get").mockImplementation(() => 96);
  fireEvent.change(field, { target: { value: "two\nlines" } });
  await tick();
  expect(held[0]).toBe("auto/96px");
  expect(field.parentElement!.style.minHeight).toBe("");
  expect(field.style.height).toBe("48px");
});

const box = () => document.querySelector("[data-scroller]")!;
describe("a finger on the conversation", () => {
  const permission = async () => {
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    server.write("p", { kind: "request", type: "permission", status: "open", message: "rm -rf build", fingerprint: "f", choices: [{ id: "yes", kind: "allow_once", name: "Allow" }, { id: "no", kind: "reject_once", name: "Reject" }] } as unknown as EntryEvent, { turn: "T" });
    await show();
    await tick(2_000);
    await scrollTo(end());
  };

  it("scrolls up as slowly as it likes, also while a card is open that looks where it stands", async () => {
    await permission();
    for (let i = 0; i < 60; i++) {
      fireEvent.touchMove(box());
      top -= 1;
      fireEvent.scroll(box());
      await tick(17);
    }
    expect(end() - top).toBe(60);
    await tick(2_000);
    await grow(200);
    expect(end() - top).toBe(260);
  });

  const row = () => document.querySelector("section[data-turn] button")!;
  const point = (type: string, pointerId: number, more: object = {}, on: Element = row()) => fireEvent(on, Object.assign(new Event(type, { bubbles: true }), { pointerId, pointerType: "touch", clientX: 0, ...more }));
  const down = (pointerType = "touch") => point("pointerdown", 0, { pointerType });

  it("while it is down on something nothing moves under it, and not under a second tap; then the end is followed again", async () => {
    await show();
    await scrollTo(end());
    const before = top;
    down();
    await grow(80);
    await grow(80);
    point("pointerup", 0);
    await tick(200);
    expect(top).toBe(before);
    down();
    await tick(200);
    point("pointerup", 0);
    await tick(200);
    expect(top).toBe(before);
    await tick(200);
    expect(top).toBe(end());
  });

  it("a step that comes above it in the same turn does not push it down", async () => {
    await permission();
    const button = () => document.querySelector("[data-buttons] button")!.getBoundingClientRect().top;
    const before = button();
    point("pointerdown", 1, {}, document.querySelector("[data-buttons] button")!);
    headAt += 52;
    await grow(52);
    expect(button()).toBe(before);
    point("pointerup", 1);
    await tick(500);
    expect(top).toBe(end());
  });

  it.each([
    ["a second finger that goes", () => { point("pointerdown", 2); point("pointerup", 2); }],
    ["a finger that began elsewhere", () => point("pointerup", 9)],
    ["a mouse that moves by", () => point("pointermove", 5, { pointerType: "mouse", buttons: 0 })],
    ["a second finger the browser takes", () => { point("pointerdown", 2); point("pointercancel", 2); }],
  ])("%s does not let go for the first", async (_, other) => {
    await show();
    await scrollTo(end());
    const before = top;
    down();
    other();
    await tick(600);
    await grow(80);
    expect(top).toBe(before);
    point("pointerup", 0);
    await tick(500);
    expect(top).toBe(end());
  });

  it("the end is followed again also when the hand moved just before it let go", async () => {
    await show();
    await scrollTo(end());
    down("mouse");
    await grow(80);
    fireEvent(box(), Object.assign(new Event("pointermove", { bubbles: true }), { pointerId: 0, pointerType: "mouse", buttons: 1 }));
    point("pointerup", 0);
    await tick(400);
    expect(top).not.toBe(end());
    await tick(300);
    expect(top).toBe(end());
  });

  it("an empty place is held as well, the bar at the side is not", async () => {
    await show();
    await scrollTo(end());
    const before = top;
    vi.spyOn(box(), "clientWidth", "get").mockReturnValue(380);
    point("pointerdown", 1, { clientX: 200 }, box());
    await grow(80);
    expect(top).toBe(before);
    point("pointerup", 1, {}, box());
    await tick(500);
    point("pointerdown", 1, { clientX: 385 }, box());
    await grow(80);
    expect(top).toBe(end());
  });

  it("the first pixels up are not taken back by what is written, and nobody loses the end by them", async () => {
    await show();
    await scrollTo(end());
    fireEvent.wheel(box());
    top -= 2;
    fireEvent.scroll(box());
    const before = top;
    await tick(100);
    await grow(80);
    expect(top).toBe(before);
    await tick(700);
    expect(top).toBe(end());
  });

  it("back at the end before that, it is followed at once, also with a hand on it", async () => {
    await show();
    await scrollTo(end());
    fireEvent.wheel(box());
    top -= 2;
    fireEvent.scroll(box());
    await tick(60);
    fireEvent.wheel(box());
    await scrollTo(end());
    await tick(900);
    fireEvent.wheel(box());
    await grow(80);
    expect(top).toBe(end());
  });

  it("a wheel during the press scrolls, and is not taken back", async () => {
    await show();
    await scrollTo(end());
    down("mouse");
    fireEvent.wheel(box());
    await scrollTo(end() - 300);
    await grow(80);
    expect(end() - top).toBe(380);
    point("pointerup", 0);
    await tick(700);
    expect(end() - top).toBe(380);
  });

  it("the card's own look at its place moves nothing under it either", async () => {
    await permission();
    const before = top;
    fireEvent.pointerDown(document.querySelector("[data-buttons] button")!, { pointerType: "touch" });
    height += 80;
    await tick(100);
    expect(top).toBe(before);
    fireEvent.pointerUp(window);
    await tick(500);
    // Let go it still waits, and still stands there.
    expect(top).toBe(before);
  });

  it.each([
    ["the browser takes it over", () => point("pointercancel", 0)],
    ["the window is left", () => fireEvent(window, new Event("blur"))],
    ["the tab is left", () => fireEvent(document, new Event("visibilitychange", { bubbles: true }))],
    ["it is never told", () => tick(11_000)],
  ])("a press without a release does not hold it for ever: %s", async (_, how) => {
    await show();
    await scrollTo(end());
    down();
    await grow(80);
    expect(top).not.toBe(end());
    await how();
    await tick();
    expect(top).toBe(end());
    await grow(80);
    expect(top).toBe(end());
  });

  it("a mouse selects as long as it likes, and one that comes back without its button is let go", async () => {
    await show();
    await scrollTo(end());
    const before = top;
    down("mouse");
    fireEvent(row(), Object.assign(new Event("pointermove", { bubbles: true }), { pointerId: 0, pointerType: "mouse", buttons: 1 }));
    await tick(30_000);
    await grow(80);
    expect(top).toBe(before);
    fireEvent(row(), Object.assign(new Event("pointermove", { bubbles: true }), { pointerId: 0, pointerType: "mouse", buttons: 0 }));
    await tick(500);
    expect(top).toBe(end());
  });

  it("the field that loses its focus by the press does not end it", async () => {
    await show();
    await scrollTo(end());
    const before = top;
    const field = screen.getByRole("textbox", { name: en.conversation.composer.placeholder });
    act(() => field.focus());
    down();
    act(() => field.blur());
    await grow(80);
    expect(top).toBe(before);
  });
});

describe("the field gives its room away for a moment, and the browser moves the view by it", () => {
  const field = () => document.querySelector<HTMLElement>("[data-composer] textarea")!;
  /** All sizes are as before when the view hears of it. */
  const blink = async (by: number) => {
    field().style.height = "auto";
    top -= by;
    field().style.height = "96px";
    await Promise.resolve();
    fireEvent.scroll(document.querySelector("[data-scroller]")!);
  };

  it.each([30, 72, 200])("that is nobody's way up, however far: %s px", async (by) => {
    await show();
    await scrollTo(end());
    await tick(1_000);
    await blink(by);
    expect(top).toBe(end());
    await grow(76);
    expect(top).toBe(end());
  });

  it("further than its neighbours are high it was not that", async () => {
    await show();
    await scrollTo(end());
    await tick(1_000);
    await blink(250);
    expect(top).toBe(end() - 250);
  });

  it("nor when the answer has grown by then", async () => {
    await show();
    await scrollTo(end());
    await tick(1_000);
    height += 76;
    await blink(200);
    expect(top).toBe(end());
  });

  it("a hand on it still counts more", async () => {
    await show();
    await scrollTo(end());
    await tick(1_000);
    fireEvent.wheel(document.querySelector("[data-scroller]")!);
    await blink(72);
    expect(top).toBe(end() - 72);
  });

  it("what changes in the conversation itself, or a clock that ticks, says nothing about the room", async () => {
    await show();
    await scrollTo(end());
    await tick(1_000);
    document.querySelector("section[data-turn]")!.setAttribute("class", "x");
    const word = [...document.querySelectorAll("header h1")].map((e) => e.firstChild!).find((n) => n.nodeType === Node.TEXT_NODE);
    if (word) word.nodeValue = "tick";
    await Promise.resolve();
    top -= 60;
    fireEvent.scroll(document.querySelector("[data-scroller]")!);
    await grow(76);
    expect(end() - top).toBe(136);
  });
});

it("nobody waits: then the chat is not searched for cards, however often it is scrolled or drawn", async () => {
  await show();
  const search = vi.spyOn(Element.prototype, "querySelectorAll");
  await scrollTo(1000);
  await scrollTo(end());
  await grow(300);
  await act(async () => void server.write("more", answer("words")));
  await tick();
  expect(search.mock.calls.filter(([what]) => String(what).includes("data-waits"))).toEqual([]);
});

describe("a card that waits, while something writes without a pause", () => {
  const ask = (more: object) => server.write("p", { kind: "request", status: "open", message: "rm -rf build", fingerprint: "f", ...more } as unknown as EntryEvent, { turn: "T" });
  const yes = { choices: [{ id: "yes", kind: "allow_once", name: "Allow" }, { id: "no", kind: "reject_once", name: "Reject" }] };
  const one = { schema: { type: "object", properties: { value: { type: "string", oneOf: [{ const: "a", title: "A" }, { const: "b", title: "B" }] } } } };
  const place = () => document.querySelector("[data-buttons]")!.getBoundingClientRect().top;
  const open = async (more: object) => {
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    ask(more);
    await show();
    await grow(0); // the browser tells of what has just been drawn
    await tick(2_000);
    await scrollTo(end());
    await tick(1_500);
  };

  it.each([
    ["a permission", { type: "permission", ...yes }],
    ["a question", { type: "question", ...one }],
    ["a plan", { type: "question", plan_approval: true, plan_title: "Move", message: "Approve?\n# Steps", ...one }],
  ])("%s stays where it is and open, below and above it; the rest is one tap away, and followed again once it is answered", async (_, more) => {
    await open(more);
    const before = place();
    const first = () => document.querySelector("[data-buttons] button")!;
    for (let n = 0; n < 20; n++) {
      if (n % 2) headAt += 30;
      await grow(30);
      expect(place()).toBe(before);
      expect(first()).not.toHaveAttribute("aria-disabled", "true");
    }
    expect(top).not.toBe(end());
    expect(screen.getByRole("button", { name: new RegExp(`^${en.conversation.toEnd}`) })).toBeInTheDocument();
    await act(async () => ask({ ...more, status: "answered", answer: { choice: "yes", value: "a" } }));
    await tick();
    await grow(10);
    expect(top).toBe(end());
    await grow(100);
    expect(top).toBe(end());
  });

  it("holds its place again right after a jump to the end", async () => {
    await open({ type: "permission", ...yes });
    await grow(300);
    fireEvent.click(screen.getByRole("button", { name: new RegExp(`^${en.conversation.toEnd}`) }));
    await tick(50);
    await scrollTo(top);
    const before = place();
    await grow(100);
    fireEvent.scroll(document.querySelector("[data-scroller]")!);
    await tick();
    expect(place()).toBe(before);
  });

  it("while it stands there the way to the end stays offered, also when the browser tells of its own scrolling", async () => {
    await open({ type: "permission", ...yes });
    headAt += 90;
    await grow(300);
    fireEvent.scroll(box());
    expect(screen.getByRole("button", { name: new RegExp(`^${en.conversation.toEnd}`) })).toBeInTheDocument();
  });

  it("one that this person may not answer holds nothing", async () => {
    await open({ type: "permission", ...yes });
    await act(async () => server.push({ type: "state", state: state(9, { working: "yes", canSend: false } as object) }));
    await tick();
    expect(document.querySelector("[data-waits]")).toBeNull();
    await grow(100);
    expect(top).toBe(end());
  });

  const second = (more: object = {}) => server.write("p2", { kind: "request", status: "open", message: "ls", fingerprint: "g", type: "permission", ...yes, ...more } as unknown as EntryEvent, { turn: "T" });
  const gone = async () => {
    await act(async () => ask({ type: "permission", ...yes, status: "answered", answer: { choice: "yes" } }));
    height -= 100;
    await tick();
    await grow(0);
  };

  it("two of them: the first is answered elsewhere, and the second stays where it is", async () => {
    await open({ type: "permission", ...yes });
    await act(async () => second());
    await tick();
    await grow(0);
    await tick(1_500);
    await grow(300);
    const places = () => [...document.querySelectorAll("[data-buttons]")].map((e) => e.getBoundingClientRect().top);
    const [, before] = places();
    await gone();
    expect(places()).toEqual([before]);
    await grow(300);
    expect(places()).toEqual([before]);
    expect(top).not.toBe(end());
  });

  it("the next one is cut by the edge, and the reader does not follow: it comes up as far as its buttons need", async () => {
    await open({ type: "permission", ...yes });
    await act(async () => second());
    await tick();
    await grow(900);
    fireEvent.wheel(box());
    await scrollTo(headAt + 120 - room); // of the second only its beginning is in sight
    await tick(1_000);
    await grow(50);
    const places = () => [...document.querySelectorAll("[data-buttons]")].map((e) => e.getBoundingClientRect().top);
    expect(places()).toEqual([SCREEN - 120, SCREEN - 20]);
    await gone();
    expect(places()).toEqual([SCREEN - 40 - 12]);
  });

  it("the next one is out of sight: it is brought in, not left behind", async () => {
    await open({ type: "permission", ...yes });
    await act(async () => second());
    await tick();
    await grow(0);
    await tick(1_500);
    await grow(900);
    room = 480; // the keyboard: the first keeps its place, the second is under it
    await grow(0);
    await gone();
    const at = document.querySelector("[data-buttons]")!.getBoundingClientRect();
    expect(at.top).toBeGreaterThanOrEqual(0);
    expect(at.bottom).toBeLessThanOrEqual(480);
  });

  it("who sends something sees it, also when their bubble is drawn anew a moment later; then the card stands still again", async () => {
    await open({ type: "permission", ...yes });
    await grow(20);
    const before = place();
    height += 110;
    fireEvent.change(screen.getByRole("textbox", { name: en.conversation.composer.placeholder }), { target: { value: "mine" } });
    await tick();
    fireEvent.click(screen.getByRole("button", { name: en.conversation.composer.sendLater }));
    await tick();
    expect(top).toBe(end());
    const bubble = () => [...document.querySelectorAll("article")].find((e) => e.textContent!.includes("mine"));
    const first = bubble();
    expect(first).toBeDefined();
    // Away for a moment: the browser has less to scroll, and the card comes down.
    height -= 110;
    top = end();
    fireEvent.scroll(box());
    const id = first!.getAttribute("data-message");
    await act(async () => server.push({ type: "state", state: state(9, { working: "yes", queue: [{ messageId: id, origin: "operator", state: "queued", text: "mine" }] } as object) }));
    height += 110;
    await grow(0);
    expect(bubble()).not.toBe(first);
    expect(top).toBe(end());
    expect(place()).toBeLessThan(before);
    const now = place();
    await grow(90);
    await grow(90);
    expect(place()).toBe(now);
  });

  it("a bubble that is drawn anew at the same size owes nothing: what is written later does not move the card", async () => {
    await open({ type: "permission", ...yes });
    fireEvent.change(screen.getByRole("textbox", { name: en.conversation.composer.placeholder }), { target: { value: "mine" } });
    await tick();
    fireEvent.click(screen.getByRole("button", { name: en.conversation.composer.sendLater }));
    await tick();
    const first = [...document.querySelectorAll("article")].find((e) => e.textContent!.includes("mine"))!;
    await act(async () => server.push({ type: "state", state: state(9, { working: "yes", queue: [{ messageId: first.getAttribute("data-message"), origin: "operator", state: "queued", text: "mine" }] } as object) }));
    await tick();
    expect(first.isConnected).toBe(false);
    const now = place();
    await grow(90);
    expect(place()).toBe(now);
  });

  it("a bubble that is drawn anew long after is no reason to move the card", async () => {
    await open({ type: "permission", ...yes });
    fireEvent.change(screen.getByRole("textbox", { name: en.conversation.composer.placeholder }), { target: { value: "mine" } });
    await tick();
    fireEvent.click(screen.getByRole("button", { name: en.conversation.composer.sendLater }));
    await tick(11_000);
    await grow(300);
    const now = place();
    const bubble = [...document.querySelectorAll("article")].find((e) => e.textContent!.includes("mine"))!;
    const again = bubble.cloneNode(true);
    bubble.replaceWith(again);
    await grow(50);
    expect(place()).toBe(now);
    again.parentNode!.replaceChild(bubble, again); // React's own again
  });

  it("the browser rounds what it scrolls, and the card does not creep by it", async () => {
    await open({ type: "permission", ...yes });
    const before = place();
    vi.spyOn(Element.prototype, "scrollTop", "set").mockImplementation(function (this: Element, to: number) { if (this.hasAttribute("data-scroller")) top = Math.max(0, Math.min(Math.floor(to), height - room)); });
    for (let n = 0; n < 30; n++) {
      headAt += 22.4;
      await grow(22.4);
    }
    expect(Math.abs(place() - before)).toBeLessThan(1.5);
  });

  it("who goes to the end leaves it, and then the end is followed", async () => {
    await open({ type: "permission", ...yes });
    await grow(900);
    fireEvent.click(screen.getByRole("button", { name: new RegExp(`^${en.conversation.toEnd}`) }));
    await tick();
    expect(top).toBe(end());
    await grow(100);
    expect(top).toBe(end());
  });

  it("back at the end nothing moves the card: the way there keeps its room, out of sight and out of reach, as long as somebody waits", async () => {
    await open({ type: "permission", ...yes });
    const row = () => document.querySelector("[data-to-end]");
    expect(row()).toBeNull();
    fireEvent.wheel(box());
    await scrollTo(end() - 300);
    expect(row()).toBeVisible();
    await scrollTo(end());
    await tick(600);
    expect(row()).not.toBeNull();
    expect(row()).not.toBeVisible();
    expect(screen.queryByRole("button", { name: new RegExp(`^${en.conversation.toEnd}`) })).toBeNull();
    await act(async () => ask({ type: "permission", ...yes, status: "answered", answer: { choice: "yes" } }));
    await tick();
    expect(row()).toBeNull();
  });

  it("the keyboard takes its room: the card goes up only as far as its buttons need", async () => {
    await open({ type: "permission", ...yes });
    const before = place();
    room = 500;
    await grow(0);
    expect(place()).toBe(before);
    room = 300;
    await grow(0);
    expect(place()).toBe(248); // 12 px of air under it
    await grow(50);
    expect(place()).toBe(248); // 12 px of air under it
  });

  it("who has scrolled up a little keeps it in its place too, when something comes above it", async () => {
    await open({ type: "permission", ...yes });
    fireEvent.wheel(box());
    await scrollTo(end() - 50);
    const before = place();
    headAt += 30;
    await grow(30);
    expect(place()).toBe(before);
  });
});
