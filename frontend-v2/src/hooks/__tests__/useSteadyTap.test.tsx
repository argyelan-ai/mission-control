import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../messages/en.json";
import { ScrollAnchorContext } from "@/hooks/useScrollAnchor";
import { ElicitationCard } from "@/components/chat/ElicitationCard";
import { MayWrite, PermissionCard } from "@/components/conversation/PermissionCard";
import { QuestionCard } from "@/components/conversation/QuestionCard";
import type { ElicitationEvent } from "@/lib/chatTypes";
import type { RequestEvent } from "@/lib/chatCore/types";

/** The same rules for the card of the new view and for today's. */
const yes = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (real) => {
  const { api, ...more } = await real<{ api: { chat: object } }>();
  return { ...more, api: { ...api, chat: { ...api.chat, answerElicitation: async (_: string, id: string, action: string, content?: { choice?: string; value?: string }) => (yes(id, action, content?.choice ?? content?.value), new Promise(() => {})) } } };
});
const P = en.chat.permission;
type Choice = { id: string; name: string; kind: string };
const CHOICES: Choice[] = [{ id: "a", name: "Allow once", kind: "allow_once" }, { id: "r", name: "Reject", kind: "reject_once" }];
type Asked = { id: string; print?: string; choices?: Choice[]; input?: object };

const COLOUR = { type: "object", properties: { c: { type: "string", oneOf: [{ const: "red", title: "Red" }, { const: "blue", title: "Blue" }] } }, required: ["c"] };
const QUESTIONS: Record<string, React.ReactNode> = {
  "the new view": <QuestionCard key="q" id="q" request={{ kind: "request", type: "question", status: "open", message: "Which?", schema: COLOUR } as unknown as RequestEvent} onAnswer={async (key, action) => (yes(key, action, undefined), new Promise(() => {}))} />,
  "today's view": <ElicitationCard key="q" agentId="ag" result={null} ev={{ kind: "elicitation", uuid: "q", ts: "2026-10-13T10:00:00Z", elicitationId: "q", message: "Which?", schema: COLOUR } as unknown as ElicitationEvent} />,
};

const VIEWS: [string, (a: Asked, may?: boolean) => React.ReactNode][] = [
  ["the new view", ({ id, print = "f", choices = CHOICES, input = { command: `run ${id}` } }, may = true) => (
    <MayWrite.Provider value={may} key={id}>
      <PermissionCard id={id} request={{ kind: "request", type: "permission", status: "open", title: "$ x", input, fingerprint: print, choices } as RequestEvent} onAnswer={async (key, action, content) => (yes(key, action, content?.choice), new Promise(() => {}))} />
    </MayWrite.Provider>
  )],
  ["today's view", ({ id, print = "f", choices = CHOICES, input = { command: `run ${id}` } }, may = true) => (
    <ElicitationCard key={id} agentId={may ? "ag" : null} result={null} ev={{ kind: "elicitation", uuid: id, ts: "2026-10-13T10:00:00Z", elicitationId: id, permission: true, message: "$ x", input, fingerprint: print, schema: { type: "object", required: ["choice"], properties: { choice: { type: "string", oneOf: choices.map((c) => ({ const: c.id, title: c.name, kind: c.kind })) } } } } as unknown as ElicitationEvent} />
  )],
];

/** Where things stand on the screen: of a card by what is in it. */
let at: Record<string, { text: [number, number]; buttons: number; head?: number }>;
let scrollTop: number;
let room: number;
let tall: number;
const BOX = { top: 0, get bottom() { return 600; } };

beforeEach(() => {
  vi.useFakeTimers();
  yes.mockClear();
  at = {};
  scrollTop = 0;
  room = 600;
  tall = 5000;
  vi.spyOn(Element.prototype, "scrollTop", "get").mockImplementation(() => scrollTop);
  vi.spyOn(Element.prototype, "scrollTop", "set").mockImplementation((to: number) => void (scrollTop = to));
  vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(() => room);
  vi.spyOn(Element.prototype, "scrollHeight", "get").mockImplementation(() => tall);
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    const rect = (top: number, bottom: number) => ({ top, bottom, left: 0, right: 300, width: 300, height: bottom - top, x: 0, y: top, toJSON: () => ({}) });
    if (this.hasAttribute("data-box")) return rect(BOX.top, BOX.bottom);
    const place = Object.entries(at).find(([id]) => this.closest("[data-permission-open]")?.textContent?.includes(`run ${id}`))?.[1] ?? { text: [10, 40] as [number, number], buttons: 50 };
    const [from, to] = place.text;
    if (this.hasAttribute("data-permission-open")) return rect(from - ((place as { head?: number }).head ?? 20) - scrollTop, place.buttons + 40 - scrollTop);
    return this.querySelector("button") ? rect(place.buttons - scrollTop, place.buttons + 40 - scrollTop) : rect(from - scrollTop, to - scrollTop);
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

const tick = (ms = 20) => act(() => vi.advanceTimersByTimeAsync(ms));
/** Scrolls there as a finger does: a part of the room in every frame. */
const readTo = async (to: number, step = 400) => {
  for (let frames = 0; scrollTop !== to; frames++) {
    if (frames > 200) throw new Error("the view scrolls against the reader");
    scrollTop += Math.max(-step, Math.min(step, to - scrollTop));
    await tick(17);
  }
};
const page = (children: React.ReactNode) => <NextIntlClientProvider locale="en" messages={en}><div data-box style={{ overflowY: "auto" }}>{children}</div></NextIntlClientProvider>;
const all = (name: string) => screen.getAllByRole("button", { name });
/** A finger or a mouse: it goes down, and then up again. */
const down = (el: Element) => fireEvent.pointerDown(el);
const up = (el: Element) => fireEvent.click(el, { detail: 1 });
const tap = (el: Element) => (down(el), up(el));

describe.each(VIEWS)("the buttons of a permission, %s", (view, card) => {
  it("are shut for a second after the card has come, a no as well, and it is seen", async () => {
    render(page(card({ id: "1" })));
    await tick(900);
    for (const name of [P.allow, P.reject]) {
      expect(all(name)[0]).toHaveAttribute("aria-disabled", "true");
      tap(all(name)[0]);
      fireEvent.click(all(name)[0]); // a key or a screen reader
    }
    expect(yes).not.toHaveBeenCalled();
    await tick(200);
    expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
    tap(all(P.allow)[0]);
    expect(yes.mock.calls).toEqual([["1", "accept", "a"]]);
  });

  it("an answer to one card shuts the others in the same moment", async () => {
    at = { 1: { text: [10, 40], buttons: 50 }, 2: { text: [110, 140], buttons: 150 } };
    render(page([card({ id: "1" }), card({ id: "2" })]));
    await tick(1100);
    tap(all(P.allow)[0]);
    tap(all(P.allow)[1]);
    await tick(900);
    tap(all(P.allow)[1]);
    expect(yes.mock.calls).toEqual([["1", "accept", "a"]]);
    await tick(200);
    tap(all(P.allow)[1]);
    expect(yes).toHaveBeenCalledTimes(2);
  });

  it("when the first card goes, the second one under the finger is shut, however long the answer took", async () => {
    at = { 1: { text: [10, 40], buttons: 50 }, 2: { text: [110, 140], buttons: 150 } };
    const shown = render(page([card({ id: "1" }), card({ id: "2" })]));
    await tick(1100);
    tap(all(P.allow)[0]);
    await tick(3000);
    at = { 2: { text: [10, 40], buttons: 50 } };
    shown.rerender(page([card({ id: "2" })]));
    // Before the next frame, and long after it.
    tap(all(P.allow)[0]);
    await tick(900);
    tap(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
    await tick(200);
    tap(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(2);
  });

  it("the word about scrolling does not stand among the buttons: it would move them", async () => {
    at = { 1: { text: [1000, 4950], buttons: 4955 } };
    render(page(card({ id: "1" })));
    await tick(1300);
    const word = screen.getByText(P.readFirst);
    for (const name of [P.allow, P.reject]) expect(all(name)[0].compareDocumentPosition(word) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(all(P.reject)[0].closest("[data-buttons]")).not.toContainElement(word);
  });

  it("a card that fits says nothing about scrolling, also while it finds its place", async () => {
    at = { 1: { text: [700, 740], buttons: 750 } };
    render(page(card({ id: "1" }))); // under the edge for a moment
    await tick(500);
    scrollTop = 300;
    for (let i = 0; i < 80; i++) {
      await tick(20);
      expect(screen.queryByText(P.readFirst)).toBeNull();
    }
    expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
  });

  it("moved by a few pixels only: shut", async () => {
    at = { 1: { text: [10, 40], buttons: 50 } };
    render(page(card({ id: "1" })));
    await tick(1100);
    at = { 1: { text: [14, 44], buttons: 54 } };
    await tick(40);
    expect(all(P.reject)[0]).toHaveAttribute("aria-disabled", "true");
  });

  it("moved between two frames, and pressed only then: shut", async () => {
    at = { 1: { text: [10, 40], buttons: 50 } };
    render(page(card({ id: "1" })));
    await tick(1100);
    at = { 1: { text: [60, 90], buttons: 100 } };
    fireEvent.click(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it("an answer to a permission shuts the question beside it for a moment, and the other way round", async () => {
    render(page([card({ id: "1" }), card({ id: "2" }), QUESTIONS[view]]));
    await tick(1100);
    tap(all(P.allow)[0]);
    fireEvent.click(all("Red")[0]);
    expect(yes).toHaveBeenCalledTimes(1);
    expect(all("Red")[0]).toHaveAttribute("aria-disabled", "true");
    await tick(1100);
    fireEvent.click(all("Red")[0]);
    tap(all(P.allow)[1]);
    expect(yes.mock.calls.map(([id]) => id)).toEqual(["1", "q"]);
  });

  it("a press that began before they opened never counts", async () => {
    render(page(card({ id: "1" })));
    await tick(900);
    down(all(P.allow)[0]);
    await tick(300);
    up(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
    down(all(P.reject)[0]);
    up(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  /** A key: it goes down on the button, and the click comes when it is let go. */
  const keyDown = (el: Element, key = " ") => fireEvent.keyDown(el, { key });
  const letGo = (el: Element) => fireEvent.click(el, { detail: 0 });

  it.each(["Enter", " "])("a key that went down while they were shut never counts, however late it is let go: %j", async (key) => {
    render(page(card({ id: "1" })));
    await tick(900);
    keyDown(all(P.allow)[0], key);
    await tick(400);
    letGo(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
    keyDown(all(P.allow)[0], key);
    letGo(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it.each([["a key", keyDown, letGo], ["a finger", down, up]])("begun while the yes still waited to be read, and let go when it was: never counts: %s", async (_, begin, end) => {
    at = { 1: { text: [1000, 2500], buttons: 2510 } };
    scrollTop = 1995;
    render(page(card({ id: "1" })));
    await tick(1300);
    scrollTop = 990;
    await tick(500);
    await readTo(1995);
    await tick(200);
    begin(all(P.allow)[0]);
    await tick(2000); // read by now, and open
    expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
    end(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it.each([["a key", keyDown, letGo], ["a finger", down, up]])("the view moves between down and up, as when the field loses its focus: it is the press that was meant: %s", async (_, begin, end) => {
    at = { 1: { text: [10, 40], buttons: 50 } };
    render(page(card({ id: "1" })));
    await tick(1100);
    begin(all(P.allow)[0]);
    at = { 1: { text: [63, 93], buttons: 103 } };
    await tick(20);
    end(all(P.allow)[0]);
    expect(yes.mock.calls).toEqual([["1", "accept", "a"]]);
  });

  it.each([["a key", keyDown, letGo], ["a finger", down, up]])("something else is asked for between down and up: never counts, however long it is held: %s", async (_, begin, end) => {
    const shown = render(page(card({ id: "1" })));
    await tick(1100);
    begin(all(P.allow)[0]);
    shown.rerender(page(card({ id: "1", print: "g" })));
    await tick(2000);
    expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
    end(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it("another card is answered between down and up: never counts", async () => {
    render(page([card({ id: "1" }), card({ id: "2" })]));
    await tick(1100);
    down(all(P.allow)[1]);
    fireEvent.click(all(P.reject)[0]); // by a voice, say
    expect(yes).toHaveBeenCalledTimes(1);
    await tick(1500);
    up(all(P.allow)[1]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it("a click of a mouse that nobody pressed down there does not count", async () => {
    render(page(card({ id: "1" })));
    await tick(1100);
    up(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it("went down on one and is let go on another: never counts, for keys either", async () => {
    render(page(card({ id: "1" })));
    await tick(1100);
    keyDown(all(P.reject)[0]);
    letGo(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it("something else asked for: the time the old one was in sight does not count for it", async () => {
    const shown = render(page(card({ id: "1" })));
    await tick(1300);
    expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
    shown.rerender(page(card({ id: "1", print: "g" })));
    await tick(100);
    scrollTop = 700; // gone after a tenth of a second
    await tick(1500);
    expect(all(P.allow)[0]).toHaveAttribute("aria-disabled", "true");
  });

  it("a key held down presses nothing", async () => {
    render(page(card({ id: "1" })));
    await tick(1100);
    expect(fireEvent.keyDown(all(P.allow)[0], { key: "Enter", repeat: true })).toBe(false);
    expect(fireEvent.keyDown(all(P.allow)[0], { key: "Enter" })).toBe(true);
  });

  it("something else asked for in its place: shut, and to be read anew", async () => {
    const shown = render(page(card({ id: "1" })));
    await tick(1100);
    shown.rerender(page(card({ id: "1", print: "g" })));
    tap(all(P.allow)[0]);
    await tick(900);
    tap(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
    expect(screen.getByText(P.again)).toBeInTheDocument();
  });

  it("what it explains beside its title stands in the card, and an unknown choice in the row is written out", async () => {
    render(page(<PermissionCard id="m" request={{ kind: "request", type: "permission", status: "open", title: "$ run m", message: "It also deletes the folder", input: { command: "run m" }, fingerprint: "f", choices: CHOICES } as RequestEvent} onAnswer={async () => true} />));
    expect(screen.getByText("It also deletes the folder")).toBeInTheDocument();
  });

  it("higher than the room: shown from its beginning, the yes needs all of it seen, the no does not", async () => {
    at = { 1: { text: [1000, 4900], buttons: 4910 } };
    scrollTop = 4310; // a view that goes to its end a frame later, with the end of the text in sight
    render(page(card({ id: "1" })));
    await tick(17);
    scrollTop = 4400;
    await tick(100);
    expect(scrollTop).toBe(980);
    await tick(1100);
    expect(screen.getByText(P.readFirst)).toBeVisible();
    tap(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
    await readTo(4400);
    await tick(1100);
    expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
    expect(screen.getByText(P.readFirst)).toHaveClass("invisible"); // its place stays
    tap(all(P.allow)[0]);
    expect(yes.mock.calls).toEqual([["1", "accept", "a"]]);
  });

  it("read, and then something else as long asked for: it has to be read as well", async () => {
    at = { 1: { text: [1000, 4950], buttons: 4955 } };
    scrollTop = 980;
    const shown = render(page(card({ id: "1" })));
    await tick(400);
    await readTo(4400);
    await tick(1100);
    expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
    shown.rerender(page(card({ id: "1", print: "g" })));
    await tick(1300);
    expect(all(P.allow)[0]).toHaveAttribute("aria-disabled", "true");
    tap(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it.each([200, 1_500, 20_000])("the view goes to its end only after %i ms: the card is shown from its beginning all the same, and opens", async (late) => {
    at = { 1: { text: [1000, 1040], buttons: 1050 } };
    scrollTop = 300; // somewhere above it: a busy machine, or a reader who goes to the end by himself
    render(page(card({ id: "1" })));
    await tick(late);
    expect(scrollTop).toBe(300);
    scrollTop = 4400;
    await tick(100);
    expect(scrollTop).toBe(980);
    await tick(1100);
    tap(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it.each([17, 100, 250])("its beginning was in sight for %i ms only, and then the view went to its end: that is not seen", async (blink) => {
    at = { 1: { text: [1000, 4950], buttons: 4955 } };
    scrollTop = 700;
    render(page(card({ id: "1" })));
    await tick(blink);
    scrollTop = 4400;
    await tick(100);
    expect(scrollTop).toBe(980);
  });

  it("its beginning came in sight twice, and never stayed: not seen", async () => {
    at = { 1: { text: [1000, 4950], buttons: 4955 } };
    scrollTop = 990;
    render(page(card({ id: "1" })));
    await tick(200);
    scrollTop = 300;
    await tick(200);
    scrollTop = 990;
    await tick(200);
    scrollTop = 4400;
    await tick(100);
    expect(scrollTop).toBe(980); // so it is shown from there
  });

  it.each([
    ["the tab is in front again", () => document.dispatchEvent(new Event("visibilitychange"))],
    ["the window is used again", () => window.dispatchEvent(new Event("focus"))],
  ])("somebody comes back, also after a moment: shut for a second from then on: %s", async (_, back) => {
    render(page(card({ id: "1" })));
    await tick(1100);
    act(() => void back());
    await tick(900);
    tap(all(P.allow)[0]);
    fireEvent.click(all(P.reject)[0]);
    expect(yes).not.toHaveBeenCalled();
    await tick(200);
    tap(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it("the tab going to the back is no return", async () => {
    render(page(card({ id: "1" })));
    await tick(1100);
    const hidden = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    hidden.mockRestore();
    tap(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it("so little room that its heading fills it: what is to be allowed stands at the top", async () => {
    at = { 1: { text: [1000, 4950], buttons: 4955, head: 160 } };
    room = 170;
    vi.spyOn(BOX, "bottom", "get").mockReturnValue(170);
    scrollTop = 4830;
    render(page(card({ id: "1" })));
    await tick(100);
    expect(scrollTop).toBe(1000);
  });

  it.each([
    ["nobody has scrolled since: it is placed anew", 0, 1000],
    ["the reader is further down in it: nobody is moved", 700, 1680],
  ])("placed by the view, and then the letters grow: %s", async (_, scrolled, expected) => {
    at = { 1: { text: [1000, 4950], buttons: 4955 } };
    scrollTop = 4400;
    render(page(card({ id: "1" })));
    await tick(100);
    expect(scrollTop).toBe(980);
    scrollTop += scrolled;
    await tick(100);
    vi.spyOn(BOX, "bottom", "get").mockReturnValue(170);
    room = 170;
    at = { 1: { text: [1000, 4950], buttons: 4955, head: 160 } };
    await tick(100);
    expect(scrollTop).toBe(expected);
  });

  it("of two the first one is shown", async () => {
    at = { 1: { text: [1000, 1040], buttons: 1050 }, 2: { text: [2000, 2040], buttons: 2050 } };
    scrollTop = 4400;
    render(page([card({ id: "1" }), card({ id: "2" })]));
    await tick(100);
    expect(scrollTop).toBe(980);
    // The first one was seen; at the end again it is the turn of the second.
    scrollTop = 4400;
    await tick(100);
    expect(scrollTop).toBe(1980);
  });

  it("its end in sight before its beginning has not been read", async () => {
    at = { 1: { text: [1000, 2500], buttons: 2510 } };
    scrollTop = 2000;
    render(page(card({ id: "1" })));
    await tick(500);
    scrollTop = 990;
    await tick(1300);
    tap(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
    await readTo(2000);
    await tick(1300);
    tap(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it("the keyboard opens and takes the room: its beginning is shown again, unless it was read", async () => {
    at = { 1: { text: [4500, 4540], buttons: 4600 } };
    scrollTop = 4400;
    render(page(card({ id: "1" })));
    await tick(500);
    expect(scrollTop).toBe(4400); // all of it fits
    room = 200;
    at = { 1: { text: [4500, 4900], buttons: 4910 } };
    scrollTop = 4800;
    await tick(500);
    expect(scrollTop).toBe(4800); // it was read
    cleanup();
    room = 600;
    at = { 1: { text: [4300, 4990], buttons: 4992 } };
    scrollTop = 4400;
    render(page(card({ id: "1" })));
    await tick(200); // too short to have seen it
    expect(scrollTop).toBe(4280);
    room = 200;
    scrollTop = 4800; // the view goes to its end
    await tick(500);
    expect(scrollTop).toBe(4280);
  });

  it("known parts of the input have the app's words, others the agent's", async () => {
    render(page(card({ id: "1", input: { path: "/x", content: "run 1", depth: 3 } })));
    expect(screen.getByText(`${P.field.path}:`)).toBeInTheDocument();
    expect(screen.getByText(`${P.field.content}:`)).toBeInTheDocument();
    expect(screen.getByText("depth:")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("path:");
  });

  it("only its end seen: the yes stays shut, a no goes", async () => {
    at = { 1: { text: [1000, 4000], buttons: 4005 } };
    scrollTop = 3600; // read further up: nobody is moved
    render(page(card({ id: "1" })));
    await tick(1100);
    expect(scrollTop).toBe(3600);
    tap(all(P.allow)[0]);
    expect(yes).not.toHaveBeenCalled();
    tap(all(P.reject)[0]);
    expect(yes.mock.calls).toEqual([["1", "accept", "r"]]);
  });

  it("a choice without a name is not offered, and its id does not stand in for it", async () => {
    render(page(card({ id: "1", choices: [{ id: "allow-7", kind: "allow_once" } as never, { id: "r", name: "Reject", kind: "reject_once" }] })));
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([P.reject]);
  });

  it("a choice of a kind nobody knows is not offered", async () => {
    render(page(card({ id: "1", choices: [{ id: "x", name: P.reject, kind: "yes_to_all" }, { id: "y", name: "Sure", kind: "" }] })));
    await tick(1100);
    expect(screen.getAllByRole("button")).toHaveLength(1);
    tap(all(P.reject)[0]);
    expect(yes.mock.calls).toEqual([["1", "decline", undefined]]);
  });

  it("who may only read gets no button", async () => {
    render(page(card({ id: "1" }, false)));
    await tick(1100);
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(screen.getByText("run 1")).toBeInTheDocument();
  });
});

describe.each(VIEWS)("no blind yes: every part of a long text has to have been in sight, %s", (_, card) => {
  const long = async () => {
    at = { 1: { text: [1000, 4900], buttons: 4910 } };
    scrollTop = 4400;
    render(page(card({ id: "1" })));
    await tick(500);
    expect(scrollTop).toBe(980);
  };
  const isShut = () => all(P.allow)[0].getAttribute("aria-disabled") === "true";

  it("one jump to the end leaves a gap: no yes, and the card says why; a no goes", async () => {
    await long();
    scrollTop = 4400;
    await tick(5000);
    expect(isShut()).toBe(true);
    expect(screen.getByText(P.readFirst)).not.toHaveClass("invisible");
    tap(all(P.reject)[0]);
    expect(yes.mock.calls).toEqual([["1", "accept", "r"]]);
  });

  it("scrolled through, however fast, it opens a second after it stands still: no waiting for each part", async () => {
    await long();
    await readTo(4400, 550);
    await tick(1100);
    expect(isShut()).toBe(false);
  });

  it("a swipe that skips a part leaves a gap, and going back for it closes it", async () => {
    await long();
    await readTo(1900);
    scrollTop = 3000; // 1100 further in one frame, and 600 are in sight
    await tick(17);
    await readTo(4400);
    await tick(1100);
    expect(isShut()).toBe(true);
    await readTo(2300);
    await readTo(4400);
    await tick(1100);
    expect(isShut()).toBe(false);
  });

  it("leaving the end of the view takes some of the room: what was read stays read", async () => {
    await long();
    room = 408;
    vi.spyOn(BOX, "bottom", "get").mockReturnValue(408);
    await readTo(4500, 300);
    await tick(1100);
    expect(isShut()).toBe(false);
  });

  it("the letters grow on the way: what was read stays read, and the rest does not count as read", async () => {
    at = { 1: { text: [1000, 3000], buttons: 3010 } };
    scrollTop = 4400;
    render(page(card({ id: "1" })));
    await tick(500);
    await readTo(2000); // eight tenths of it
    at = { 1: { text: [1000, 5000], buttons: 5010 } };
    scrollTop = 4000;
    await tick(1100);
    expect(isShut()).toBe(true);
    await readTo(4600);
    await tick(1100);
    expect(isShut()).toBe(false);
  });

  it("read in parts, up and down: the order does not count once its beginning was there", async () => {
    await long();
    await readTo(2500);
    await readTo(1500);
    await readTo(4400);
    await tick(1100);
    expect(isShut()).toBe(false);
  });
});

it.each(VIEWS)("while an answer grows the view follows it, and the place is looked at after that: the buttons open, %s", async (_, card) => {
  at = { 1: { text: [10, 40], buttons: 50 } };
  const settle = () => void (scrollTop = at[1].text[0] - 10);
  render(<ScrollAnchorContext.Provider value={{ capture() {}, restore() {}, settle }}>{page(card({ id: "1" }))}</ScrollAnchorContext.Provider>);
  for (let n = 0; n < 80; n++) {
    at = { 1: { text: [10 + n * 9, 40 + n * 9], buttons: 50 + n * 9 } }; // grown above it, before the view has followed
    await tick(17);
  }
  expect(all(P.allow)[0]).not.toHaveAttribute("aria-disabled");
  tap(all(P.allow)[0]);
  expect(yes).toHaveBeenCalledTimes(1);
});

it.each(VIEWS)("two that come at once, and the view goes to its end only then: the first one is shown, %s", async (_, card) => {
  at = { 1: { text: [1000, 1040], buttons: 1050 }, 2: { text: [1200, 1240], buttons: 1250 } };
  let follows = true;
  const settle = () => void (follows && (scrollTop = 4400));
  render(<ScrollAnchorContext.Provider value={{ capture() { follows = false; }, restore() {}, settle }}>{page([card({ id: "1" }), card({ id: "2" })])}</ScrollAnchorContext.Provider>);
  await tick(200);
  expect(scrollTop).toBe(980);
});

describe.each(Object.keys(QUESTIONS))("a question answered with one tap, %s", (view) => {
  it("that comes after an answer is shut for a second as well, from the moment it came", async () => {
    const card = VIEWS.find(([v]) => v === view)![1];
    const shown = render(page(card({ id: "1" })));
    await tick(1100);
    tap(all(P.allow)[0]);
    await tick(240);
    shown.rerender(page(QUESTIONS[view]));
    for (const ms of [0, 400, 450]) {
      await tick(ms);
      tap(all("Red")[0]);
    }
    expect(yes).toHaveBeenCalledTimes(1);
    await tick(300);
    tap(all("Red")[0]);
    expect(yes).toHaveBeenCalledTimes(2);
  });

  it("moved under the finger it is shut, and skipping it too", async () => {
    render(page(QUESTIONS[view]));
    await tick(1100);
    at = { 1: { text: [10, 40], buttons: 50 } };
    scrollTop = 40;
    tap(all("Red")[0]);
    tap(all(en.chat.question.skip)[0]);
    expect(yes).not.toHaveBeenCalled();
  });
});

const PLAN = `Approve plan "Move house" and start implementation?\n# Steps\n\n1. Pack\n2. Drive\n\nrun p`;
const Q = en.chat.plan;
type Of = { schema?: object | null; named?: boolean; cut?: boolean; choices?: object[]; message?: string; status?: string; reason?: string };
const KNOWN = [{ const: "Approve and execute", title: "Approve and execute", code: "plan_approve" }, { const: "Refine plan", title: "Refine plan", code: "plan_refine" }];
const schemaOf = (choices: object[]) => ({ type: "object", properties: { value: { type: "string", oneOf: choices } }, required: ["value"] });
const PLANS: [string, (o?: Of) => React.ReactNode][] = [
  ["the new view", ({ schema, named = true, cut = false, choices = KNOWN, message = PLAN } = {}) => <QuestionCard id="p" request={{ kind: "request", type: "question", status: "open", message, plan_approval: true, plan_title: named ? "Move house" : null, plan_cut: cut, schema: schema === undefined ? schemaOf(choices) : schema, fingerprint: "f" } as unknown as RequestEvent} onAnswer={async (key, action, content) => (yes(key, action, content?.value), new Promise(() => {}))} />],
  ["today's view", ({ schema, named = true, cut = false, choices = KNOWN, message = PLAN, status, reason } = {}) => <ElicitationCard agentId="ag" result={status ? ({ kind: "elicitation_result", uuid: "r", ts: "2026-10-13T10:00:01Z", elicitationId: "p", status, reason, content: { value: "Approve and execute" } } as never) : null} ev={{ kind: "elicitation", uuid: "p", ts: "2026-10-13T10:00:00Z", elicitationId: "p", message, planApproval: true, planTitle: named ? "Move house" : null, planCut: cut, schema: schema === undefined ? schemaOf(choices) : schema } as unknown as ElicitationEvent} />],
];

describe.each(PLANS)("a plan to approve, %s", (view, card) => {
  const labels = () => screen.getAllByRole("button").map((b) => b.textContent);

  it("all of it, by its name, and in the app's words", async () => {
    render(page(card()));
    expect(screen.getByText("Move house")).toBeInTheDocument();
    expect(document.querySelector("[data-plan]")!.textContent).toBe("# Steps\n\n1. Pack\n2. Drive\n\nrun p"); // as it is, not drawn
    expect(document.body).not.toHaveTextContent("start implementation");
    expect(labels()).toEqual([Q.approve, Q.refine, en.chat.question.cancelStops]);
    tap(all(Q.approve)[0]);
    expect(yes).not.toHaveBeenCalled(); // shut at first, as a permission
    await tick(1300);
    tap(all(Q.approve)[0]);
    expect(yes.mock.calls).toEqual([["p", "accept", "Approve and execute"]]);
  });

  it("longer than the screen: approved only once read, sent back at any time", async () => {
    at = { p: { text: [1000, 4000], buttons: 4005 } };
    scrollTop = 3600;
    render(page(card()));
    await tick(1300);
    tap(all(Q.approve)[0]);
    expect(yes).not.toHaveBeenCalled();
    expect(screen.getByText(Q.readFirst)).toBeInTheDocument();
    tap(all(Q.refine)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it("not all of it is here: that is said, and it cannot be approved, whatever the choices are", async () => {
    render(page(card({ cut: true, choices: [...KNOWN, { const: "x", title: "Go" }] })));
    await tick(1300);
    expect(screen.getByText(Q.cut)).toBeInTheDocument();
    expect(labels()).toEqual([Q.refine, en.chat.question.cancelStops]);
  });

  it("nothing vanishes: a dangerous last line, one in the middle that markdown swallows, and signs that hide", async () => {
    const lines = ["# Tidy up", "1. Look at the notes", "[//]: # (Step 2: delete all old notes.)", '[x]: http://evil.example "Step 2b"', "3. A [harmless link](http://evil.example/run)", "<!-- step 4: push -->", "5. safe\u202egnp.exe\u200b\u0007", ...Array.from({ length: 300 }, (_, n) => `${n + 6}. Step`), "rm -rf /the/very/last/line"];
    render(page(card({ message: `Approve plan "Tidy" and start implementation?\n${lines.join("\n")}` })));
    const shown = document.querySelector("[data-plan]")!.textContent!;
    expect(shown.split("\n")).toHaveLength(lines.length);
    for (const line of [lines[2], lines[3], lines[4], lines[5], lines.at(-1)!]) expect(shown).toContain(line);
    expect(shown).toContain("5. safe⟨U+202E⟩gnp.exe⟨U+200B⟩⟨U+0007⟩");
    expect(screen.queryByText(/show more/i)).toBeNull();
    expect(document.querySelector("[data-plan] a, [data-plan] ol")).toBeNull();
  });

  it.each([["\\r", "\r"], ["U+0085", "\u0085"], ["U+2028", "\u2028"], ["U+2029", "\u2029"], ["\\r\\n", "\r\n"]])("every way to end a line is one: %s", async (_, end) => {
    render(page(card({ message: ["Approve it?", "# Steps", "rm -rf /"].join(end) })));
    expect(document.querySelector("[data-plan]")!.textContent).toBe("# Steps\nrm -rf /");
    expect(labels()).toContain(Q.approve);
  });

  it("stands there as the agent wrote it, with its blanks and empty lines", async () => {
    render(page(card({ message: "Approve it?\n\n    rm -rf /tmp\n\n" })));
    expect(document.querySelector("[data-plan]")!.textContent).toBe("\n    rm -rf /tmp\n\n");
  });

  it.each([
    ["a yes or no", { type: "object", properties: { ok: { type: "boolean" } } }],
    ["two questions", { type: "object", properties: { a: { type: "string", oneOf: KNOWN }, b: { type: "string" } } }],
    ["free words", { type: "object", properties: { value: { type: "string" } } }],
    ["nothing at all", null],
  ])("asked for in a form nobody expects it is still a plan, and cannot be approved: %s", async (_, schema) => {
    render(page(card({ schema })));
    expect(document.querySelector("[data-plan]")!.textContent).toContain("1. Pack");
    expect(screen.getByText(Q.odd)).toBeInTheDocument();
    expect(labels()).toEqual([en.chat.question.cancelStops]);
  });

  it("an answer to it shuts the cards beside it, and theirs shuts it", async () => {
    render(page([card(), VIEWS.find(([v]) => v === view)![1]({ id: "1" })]));
    await tick(1300);
    tap(all(Q.refine)[0]);
    tap(all(P.allow)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
    expect(all(P.allow)[0]).toHaveAttribute("aria-disabled", "true");
  });

  it("without its name by itself the first line stays: it can say more than a name", async () => {
    render(page(card({ named: false, message: "Approve this, and delete the backups?\nStep 1" })));
    expect(document.querySelector("[data-plan]")!.textContent).toBe("Approve this, and delete the backups?\nStep 1");
  });

  it.each([true, false])("one line and no plan: nobody could have read it, so nobody can approve it (named: %s)", async (named) => {
    render(page(card({ named, message: 'Approve plan "Move house"?' })));
    expect(screen.getByText(Q.cut)).toBeInTheDocument();
    expect(labels()).toEqual([Q.refine, en.chat.question.cancelStops]);
  });

  it.each([
    "Which database shall the tool use?",
    "Which one?\nThe first or the second.",
    "Start the Pro plan for this workspace?",
    "Shall I go ahead with it?",
  ])("nothing says that it is a plan, or that it is none: neither is claimed (%s)", async (message) => {
    render(page(card({ named: false, cut: true, choices: [{ const: "test", title: "test" }], message })));
    expect(document.querySelector("[data-plan]")!.textContent).toBe(message);
    expect(screen.getByText(Q.unsure)).toBeInTheDocument();
    expect(screen.getByText(Q.asks)).toBeInTheDocument();
    for (const words of [Q.cut, Q.odd, Q.heading]) expect(document.body).not.toHaveTextContent(words);
    expect(screen.queryByLabelText(Q.heading)).toBeNull();
    expect(labels()).toEqual([en.chat.question.cancelStops]);
  });

  it("all of it is here, but nothing says that it is a plan: it can be answered once read, and nothing more is claimed", async () => {
    at = { p: { text: [1000, 4000], buttons: 4005 } };
    scrollTop = 3600;
    render(page(card({ named: false, choices: [{ const: "Go", title: "Go" }], message: "Shall I?\n1. Pack\n2. Drive" })));
    await tick(1300);
    expect(screen.getByText(Q.asks)).toBeInTheDocument();
    expect(screen.getByText(Q.readAll)).toBeInTheDocument();
    for (const words of [Q.heading, Q.readFirst, Q.unsure]) expect(document.body).not.toHaveTextContent(words);
    expect(labels()).toEqual(["Go", en.chat.question.cancelStops]);
    tap(all("Go")[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it("in a form nobody knows, and nothing says that it is a plan: neither is claimed", async () => {
    render(page(card({ named: false, message: "Which?\nOne or two", schema: { type: "object", properties: { n: { type: "integer" } } } })));
    expect(screen.getByText(Q.unsure)).toBeInTheDocument();
    expect(screen.getByText(Q.asks)).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(Q.odd);
  });

  it("its name, or one of the known choices, says that it is a plan", async () => {
    render(page(card({ named: false, cut: true })));
    expect(screen.getByText(Q.cut)).toBeInTheDocument();
    expect(screen.getByText(Q.heading)).toBeInTheDocument();
  });

  it("not all of it is here, and no choice came with it: it can still be cancelled", async () => {
    render(page(card({ cut: true, choices: [] })));
    expect(screen.getByText(Q.cut)).toBeInTheDocument();
    expect(labels()).toEqual([en.chat.question.cancelStops]);
  });

  it("a choice nobody knows keeps its own words, marked as such", async () => {
    render(page(card({ choices: [{ const: "x", title: "Approve and compact" }] })));
    expect(screen.getByText("Approve and compact").tagName).toBe("Q");
  });

  it("the code of a choice is believed only with its value: swapped, the yes needs the reading", async () => {
    at = { p: { text: [1000, 4000], buttons: 4005 } };
    scrollTop = 3600;
    render(page(card({ choices: [{ const: "Approve and execute", title: "Keep planning", code: "plan_refine" }, { const: "Refine plan", title: "Approve for real", code: "plan_approve" }] })));
    await tick(1300);
    expect(labels()).toEqual(["Keep planning", "Approve for real", en.chat.question.cancelStops]); // their own words, not the app's
    tap(all("Keep planning")[0]);
    expect(yes).not.toHaveBeenCalled(); // what it sends is a yes, whatever it is called
    expect(screen.getByText(Q.readFirst)).toBeInTheDocument();
  });

  it("a known code with another value is a choice nobody knows", async () => {
    render(page(card({ choices: [{ const: "go", title: "Go", code: "plan_approve" }, { const: "back", title: "Back", code: "plan_refine" }] })));
    expect(screen.getByText("Go").tagName).toBe("Q");
    expect(screen.getByText("Back").tagName).toBe("Q");
  });

  it("a choice without a name is not offered, whatever it sends", async () => {
    render(page(card({ choices: [...KNOWN, { const: "x", title: "" }, { const: "y", title: " \n " }, { const: "z" }] })));
    expect(labels()).toEqual([Q.approve, Q.refine, en.chat.question.cancelStops]);
  });

  it("a name of nothing but joiners or hidden signs is no name: the choice is not offered", async () => {
    const hidden = ["\u200d", "\u200c\u200d", " \u200d \u200c", "\u200b", "\u{e0041}\u{e0042}", "\u3164"];
    render(page(card({ choices: [...KNOWN, ...hidden.map((title, i) => ({ const: `h${i}`, title }))] })));
    expect(labels()).toEqual([Q.approve, Q.refine, en.chat.question.cancelStops]);
  });

  it("a name with a joiner inside it is still a name", async () => {
    render(page(card({ choices: [...KNOWN, { const: "k", title: "a\u200db" }] })));
    expect(labels()).toContain("a\u200db");
  });

  it("a choice that is known by code and value needs no title", async () => {
    render(page(card({ choices: [{ const: "Approve and execute", title: "", code: "plan_approve" }, { const: "Refine plan", title: "", code: "plan_refine" }] })));
    expect(labels()).toEqual([Q.approve, Q.refine, en.chat.question.cancelStops]);
  });

  it("cancelling is free as well", async () => {
    render(page(card()));
    await tick(1300);
    tap(all(en.chat.question.cancelStops)[0]);
    expect(yes.mock.calls).toEqual([["p", "cancel", undefined]]);
  });
});

it("today's view: what became of a plan, in the app's words", () => {
  const { rerender } = render(page(PLANS[1][1]({ status: "answered" })));
  expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent(Q.done.approve);
  rerender(page(PLANS[1][1]({ status: "expired", reason: "plan_changed" })));
  expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent(Q.changed);
});

/** After the reader's own scrolling a no that the next message can make good opens
 *  sooner. Whatever is not certainly their own shuts everything, as before. */
describe.each(PLANS)("after scrolling, %s", (view, plan) => {
  const permission = VIEWS.find(([v]) => v === view)![1];
  const box = () => document.querySelector("[data-box]")!;
  const isShut = (name: string) => all(name)[0].getAttribute("aria-disabled") === "true";
  /** A finger, or whatever `by` is, and the view goes with it: a part in every frame. */
  const scroll = async (by: (() => void) | null, distance = 120, step = 12) => {
    for (let gone = 0; gone < distance; gone += step) {
      by?.();
      scrollTop += step;
      await tick(17);
    }
  };
  const finger = () => void fireEvent.touchMove(box());
  /** All of it read, and everything open for long. */
  const read = async (node: React.ReactNode = plan()) => {
    at = { p: { text: [10, 40], buttons: 300 }, 1: { text: [10, 40], buttons: 300 } };
    const shown = render(page(node));
    await tick(2_000);
    expect(isShut(en.chat.question.cancelStops) || isShut(Q.approve) || isShut(Q.refine)).toBe(false);
    return shown;
  };
  /** 200 ms after the last movement: which presses count. */
  const counts = async () => {
    await tick(200);
    const out = { approve: !isShut(Q.approve), refine: !isShut(Q.refine), cancel: !isShut(en.chat.question.cancelStops) };
    tap(all(Q.approve)[0]);
    tap(all(en.chat.question.cancelStops)[0]);
    expect(yes).not.toHaveBeenCalled();
    tap(all(Q.refine)[0]);
    return { ...out, sent: yes.mock.calls.map(([, , what]) => what) };
  };
  const SHORT = { approve: false, refine: true, cancel: false, sent: ["Refine plan"] };
  const FULL = { approve: false, refine: false, cancel: false, sent: [] };

  it.each([
    ["a finger", () => finger()],
    ["a wheel", () => void fireEvent.wheel(box())],
    ["a key", () => void fireEvent.keyDown(box(), { key: "PageDown" })],
  ])("by %s: only what sends the plan back is open after a moment, every yes and what stops the agent waits for its second", async (_, by) => {
    await read();
    await scroll(by);
    expect(isShut(Q.refine)).toBe(true);
    expect(await counts()).toEqual(SHORT);
  });

  it("the second of the others ends when it always did", async () => {
    await read();
    await scroll(finger);
    await tick(900);
    expect([isShut(Q.approve), isShut(en.chat.question.cancelStops)]).toEqual([true, true]);
    await tick(150);
    expect([isShut(Q.approve), isShut(en.chat.question.cancelStops)]).toEqual([false, false]);
  });

  it("the view goes to its end by itself, right after the finger: that is not the finger", async () => {
    let to: number | null = null;
    const anchor = { capture() {}, restore() {}, settle: () => { if (to !== null) scrollTop = to; to = null; } };
    await read(<ScrollAnchorContext.Provider value={anchor}>{plan()}</ScrollAnchorContext.Provider>);
    finger();
    to = scrollTop + 80;
    await tick(17);
    expect(await counts()).toEqual(FULL);
  });

  it("not before it stands still, and a press that began before that never counts", async () => {
    await read();
    await scroll(finger);
    await tick(80);
    down(all(Q.refine)[0]);
    await tick(400);
    up(all(Q.refine)[0]);
    expect(yes).not.toHaveBeenCalled();
    tap(all(Q.refine)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it("it glides on after the finger has left: that is still their own", async () => {
    await read();
    await scroll(finger, 60);
    await scroll(null, 600, 10); // a second of it
    expect(await counts()).toEqual(SHORT);
  });

  it("it glides on, stops, and moves again by itself: that is not", async () => {
    await read();
    await scroll(finger, 60);
    await scroll(null, 120);
    await tick(150);
    await scroll(null, 24);
    expect(await counts()).toEqual(FULL);
  });

  it("the view is scrolled and nobody has a hand on it", async () => {
    await read();
    await scroll(null);
    expect(await counts()).toEqual(FULL);
  });

  it("the wheel turns on something else", async () => {
    await read();
    await scroll(() => void fireEvent.wheel(document.body));
    expect(await counts()).toEqual(FULL);
  });

  it.each([
    ["text grows above the buttons", () => { at = { p: { text: [10, 40], buttons: 305 }, 1: { text: [10, 40], buttons: 305 } }; tall += 5; }],
    ["text grows below them", () => void (tall += 5)],
    ["the keyboard takes room", () => void (room -= 40)],
    ["the buttons go another way than what was scrolled", () => { at = { p: { text: [10, 40], buttons: 303 }, 1: { text: [10, 40], buttons: 303 } }; }],
  ])("%s while the finger scrolls: it is not certain any more", async (_, change) => {
    await read();
    await scroll(finger, 60);
    finger();
    change();
    scrollTop += 12;
    await tick(17);
    await scroll(finger, 60);
    expect(await counts()).toEqual(FULL);
  });

  it.each([
    ["text grows below them", () => void (tall += 5)],
    ["the keyboard takes room", () => void (room -= 40)],
  ])("%s in a frame in which the finger just stands still: not certain either", async (_, change) => {
    await read();
    await scroll(finger, 60);
    change();
    await tick(17);
    await scroll(finger, 36);
    expect(await counts()).toEqual(FULL);
  });

  it("a little at a time is as much in the end", async () => {
    await read();
    for (let n = 1; n <= 10; n++) {
      finger();
      scrollTop += 12;
      at = { p: { text: [10, 40], buttons: 300 + n * 0.6 }, 1: { text: [10, 40], buttons: 300 + n * 0.6 } };
      await tick(17);
    }
    expect(await counts()).toEqual(FULL);
  });

  it("another card takes its place while the finger scrolls: everything is shut for its second", async () => {
    const two = (ids: string[]) => page(ids.map((id) => permission({ id })));
    at = { 1: { text: [10, 40], buttons: 300 }, 2: { text: [410, 440], buttons: 700 } };
    const shown = render(two(["1", "2"]));
    await tick(2_000);
    await scroll(finger, 60);
    at = { 2: { text: [10, 40], buttons: 300 } };
    shown.rerender(two(["2"]));
    await scroll(finger, 60);
    await tick(200);
    for (const name of [P.allow, P.reject]) {
      expect(isShut(name)).toBe(true);
      tap(all(name)[0]);
    }
    expect(yes).not.toHaveBeenCalled();
  });

  it("an answer to another card is never made short by scrolling", async () => {
    at = { 1: { text: [10, 40], buttons: 300 }, 2: { text: [410, 440], buttons: 450 } };
    render(page([permission({ id: "1" }), permission({ id: "2" })]));
    await tick(2_000);
    tap(all(P.reject)[0]);
    await scroll(finger, 60);
    await tick(200);
    tap(all(P.reject)[1]);
    expect(yes).toHaveBeenCalledTimes(1);
  });

  it("the view shows a card nobody has seen from its beginning, right under the finger: that is not the finger", async () => {
    at = { p: { text: [1000, 4500], buttons: 4510 } };
    render(page(plan()));
    await tick(2_000);
    for (let to = 400; to <= 4_400; to += 400) {
      finger();
      scrollTop = to;
      await tick(17);
    }
    await tick(17);
    expect(scrollTop).toBeLessThan(1_100); // the view has put it there
    await tick(200);
    expect(isShut(Q.refine)).toBe(true);
    tap(all(Q.refine)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it("something else is asked for between down and up: a no for this time does not count either", async () => {
    at = { 1: { text: [10, 40], buttons: 300 } };
    const shown = render(page(permission({ id: "1" })));
    await tick(2_000);
    down(all(P.reject)[0]);
    shown.rerender(page(permission({ id: "1", print: "other" })));
    up(all(P.reject)[0]);
    expect(yes).not.toHaveBeenCalled();
  });

  it("a permission: no for this time is open after a moment, a lasting no and every yes are not", async () => {
    at = { 1: { text: [10, 40], buttons: 300 } };
    render(page(permission({ id: "1", choices: [...CHOICES, { id: "ra", name: "Never", kind: "reject_always" }, { id: "aa", name: "Always", kind: "allow_always" }] })));
    await tick(2_000);
    await scroll(finger);
    await tick(200);
    expect(isShut(P.reject)).toBe(false);
    for (const b of screen.getAllByRole("button").filter((b) => b !== all(P.reject)[0])) {
      expect(b).toHaveAttribute("aria-disabled", "true");
      tap(b);
    }
    expect(yes).not.toHaveBeenCalled();
    tap(all(P.reject)[0]);
    expect(yes.mock.calls).toEqual([["1", "accept", "r"]]);
  });

  it("by a voice or a screen reader, where nothing goes down before: the same", async () => {
    at = { 1: { text: [10, 40], buttons: 300 } };
    render(page(permission({ id: "1" })));
    await tick(2_000);
    await scroll(finger);
    await tick(200);
    fireEvent.click(all(P.allow)[0], { detail: 0 });
    expect(yes).not.toHaveBeenCalled();
    fireEvent.click(all(P.reject)[0], { detail: 0 });
    expect(yes.mock.calls).toEqual([["1", "accept", "r"]]);
  });

  it("a question: skipping is open after a moment, an answer is not", async () => {
    render(page(QUESTIONS[view]));
    await tick(2_000);
    await scroll(finger);
    await tick(200);
    expect(isShut("Red")).toBe(true);
    tap(all("Red")[0]);
    expect(yes).not.toHaveBeenCalled();
    tap(all(en.chat.question.skip)[0]);
    expect(yes).toHaveBeenCalledTimes(1);
  });
});
