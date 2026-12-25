/**
 * "Quote in reply" under an answer in the new conversation view: the selected
 * part when it lies inside the answer, else all of it, as a quote card above
 * the field (never as characters in it), without sending, with focus at the end
 * and no extra render of finished turns. Sent, it is a Markdown blockquote in
 * front of the reply, and the thread shows it as a quote again.
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, answer, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import { Refused, type Transport } from "@/lib/chatCore/transport";
import type { EntryEvent } from "@/lib/chatCore/types";

const quoteHook = vi.hoisted(() => ({ calls: 0 }));
vi.mock("@/components/chat/chatQuote", async (real) => {
  const m = await real<typeof import("@/components/chat/chatQuote")>();
  return {
    ...m,
    useChatQuote: () => {
      quoteHook.calls += 1;
      return m.useChatQuote();
    },
  };
});

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));

vi.unmock("next-intl");
const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  window.getSelection()?.removeAllRanges();
  quoteHook.calls = 0;
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
});

afterEach(() => {
  cleanup();
  window.getSelection()?.removeAllRanges();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async (locale: "en" | "de" = "en") => {
  render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC">
      <ConversationView chatId="c" />
    </NextIntlClientProvider>,
  );
  await tick();
};
const turnSections = () => [...document.querySelectorAll<HTMLElement>("section[data-turn]")];
const field = () => screen.getByRole("textbox") as HTMLTextAreaElement;
/** The quote cards above the field, their words as they are kept. */
const cards = () => [...document.querySelectorAll<HTMLElement>("[data-region=draft-quotes] blockquote")].map((q) => q.textContent);
const removeButtons = () => screen.queryAllByRole("button", { name: en.conversation.composer.removeQuote });
const sendButton = () => screen.getByRole("button", { name: en.conversation.composer.send });
const quoteButton = (scope: HTMLElement) => within(scope).getByRole("button", { name: en.conversation.actions.quote });

async function writeAnswer(text: string) {
  server.write("m", said("go", "x"));
  server.write("t", turn("ended", { message: "x" }), { turn: "T" });
  server.write("a", answer(text), { turn: "T" });
}

async function clickQuote(button: HTMLElement, clearAfterDown = false) {
  await act(async () => {
    fireEvent.pointerDown(button);
    if (clearAfterDown) window.getSelection()?.removeAllRanges();
    fireEvent.click(button);
    await Promise.resolve();
  });
}

describe("quote in reply", () => {
  it("quotes the whole answer as a card above the empty field, with focus there", async () => {
    await writeAnswer("First **bold**\n\nSecond line");
    await show();

    await clickQuote(quoteButton(turnSections()[0]));

    expect(field()).toHaveValue("");
    expect(cards()).toEqual(["First **bold**\n\nSecond line"]);
    expect(field()).toHaveFocus();
  });

  it("quotes only the selected text, even when the tap cleared the selection", async () => {
    await writeAnswer("Alpha beta gamma");
    await show();
    const node = screen.getByText("Alpha beta gamma").firstChild as Text;
    const range = document.createRange();
    range.setStart(node, 6);
    range.setEnd(node, 10);
    const sel = window.getSelection()!;
    sel.removeAllRanges();
    sel.addRange(range);

    await clickQuote(quoteButton(turnSections()[0]), true);

    expect(cards()).toEqual(["beta"]);
  });

  it("quotes a part selected in an earlier answer of the same turn", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a1", answer("Early words"), { turn: "T" });
    server.write("a2", answer("Late words"), { turn: "T" });
    await show();
    window.getSelection()!.selectAllChildren(screen.getByText("Early words"));

    await clickQuote(quoteButton(turnSections()[0]));

    expect(cards()).toEqual(["Early words"]);
  });

  it("quotes the whole answer when the selection reaches outside it", async () => {
    server.write("m1", said("first", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("First answer"), { turn: "T1" });
    server.write("m2", said("second", "y"));
    server.write("t2", turn("ended", { message: "y" }), { turn: "T2" });
    server.write("a2", answer("Second answer"), { turn: "T2" });
    await show();
    const first = screen.getByText("First answer").firstChild as Text;
    const second = screen.getByText("Second answer").firstChild as Text;
    const range = document.createRange();
    range.setStart(first, 0);
    range.setEnd(second, 6);
    const sel = window.getSelection()!;
    sel.removeAllRanges();
    sel.addRange(range);

    await clickQuote(quoteButton(turnSections()[0]));

    expect(cards()).toEqual(["First answer"]);
  });

  it("keeps the words already in the field as they are", async () => {
    await writeAnswer("Line one\nLine two");
    await show();
    const box = field();
    fireEvent.change(box, { target: { value: "First thought\nstill here" } });

    await clickQuote(quoteButton(turnSections()[0]));

    expect(box).toHaveValue("First thought\nstill here");
    expect(cards()).toEqual(["Line one\nLine two"]);
  });

  it("takes the focus and puts the cursor at the very end", async () => {
    await writeAnswer("Quoted");
    await show();
    const box = field();
    fireEvent.change(box, { target: { value: "draft" } });
    box.focus();
    box.setSelectionRange(0, 0);

    await clickQuote(quoteButton(turnSections()[0]));

    expect(box).toHaveFocus();
    expect(box.selectionStart).toBe(box.value.length);
    expect(box.selectionEnd).toBe(box.value.length);
  });

  it("sends nothing", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send });
    await writeAnswer("Quoted");
    await show();

    await clickQuote(quoteButton(turnSections()[0]));
    await tick();

    expect(cards()).toEqual(["Quoted"]);
    expect(send).not.toHaveBeenCalled();
  });

  it("offers no quote button under the operator's own message", async () => {
    await writeAnswer("Answer");
    await show();

    const article = document.querySelector("article")!;
    expect(within(article).queryByRole("button", { name: en.conversation.actions.quote })).toBeNull();
    expect(quoteButton(turnSections()[0])).toBeInTheDocument();
  });

  it("offers no quote button in a paused chat", async () => {
    server.state = state(1, { paused: true, canSend: true });
    await writeAnswer("Answer");
    await show();

    expect(screen.getByText("Answer")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: en.conversation.actions.quote })).toBeNull();
  });

  it("offers no quote button without the right to write", async () => {
    server.state = state(1, { canSend: false });
    await writeAnswer("Answer");
    await show();

    expect(screen.getByText("Answer")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: en.conversation.actions.quote })).toBeNull();
  });

  it("does not render a finished turn again while typing in the field", async () => {
    await writeAnswer("Finished answer");
    await show();
    const words = screen.getByText("Finished answer");
    const before = quoteHook.calls;
    expect(before).toBeGreaterThan(0);

    fireEvent.change(field(), { target: { value: "typing" } });
    await tick(0);

    expect(quoteHook.calls).toBe(before);
    expect(screen.getByText("Finished answer")).toBe(words);
  });

  it("has the German label on a German screen", async () => {
    expect(en.conversation.actions.quote).toBe("Quote in reply");
    expect(de.conversation.actions.quote).toBe("In der Antwort zitieren");
    await writeAnswer("Antwort");
    await show("de");

    const button = within(turnSections()[0]).getByRole("button", { name: de.conversation.actions.quote });
    expect(button).toHaveAttribute("aria-label", de.conversation.actions.quote);
    await clickQuote(button);
    expect(cards()).toEqual(["Antwort"]);
    expect(screen.getByRole("button", { name: de.conversation.composer.removeQuote })).toBeInTheDocument();
    expect(de.conversation.composer.removeQuote).toBe("Zitat entfernen"); // lang-de-ok
  });
});

describe("the quote card in the field", () => {
  const sent = () => vi.fn(async (..._: unknown[]) => ({ delivery: null, duplicate: false }));

  it("goes out as a Markdown quote, an empty line, then the reply; the field and the card are empty after", async () => {
    const send = sent();
    transport = server.transport({ send });
    await writeAnswer("Use the blue one.\nIt is faster.");
    await show();
    await clickQuote(quoteButton(turnSections()[0]));
    fireEvent.change(field(), { target: { value: "  Why faster? " } });

    fireEvent.click(sendButton());
    await tick();

    expect(send.mock.calls).toMatchObject([[{ text: "> Use the blue one.\n> It is faster.\n\nWhy faster?" }]]);
    expect(field()).toHaveValue("");
    expect(cards()).toEqual([]);
  });

  it("a quote alone can be sent, as it could when it stood in the field", async () => {
    const send = sent();
    transport = server.transport({ send });
    await writeAnswer("Quoted");
    await show();
    await clickQuote(quoteButton(turnSections()[0]));

    expect(sendButton()).toBeEnabled();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();

    expect(send.mock.calls).toMatchObject([[{ text: "> Quoted" }]]);
  });

  it("several quotes stand one below the other, each goes out as its own block, and one can be removed", async () => {
    const send = sent();
    transport = server.transport({ send });
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a1", answer("First part"), { turn: "T" });
    server.write("m2", said("more", "y"));
    server.write("t2", turn("ended", { message: "y" }), { turn: "T2" });
    server.write("a2", answer("Second part"), { turn: "T2" });
    server.write("m3", said("again", "z"));
    server.write("t3", turn("ended", { message: "z" }), { turn: "T3" });
    server.write("a3", answer("Third part"), { turn: "T3" });
    await show();
    for (const n of [0, 1, 2]) await clickQuote(quoteButton(turnSections()[n]));
    // The same words twice by mistake: they stand once.
    await clickQuote(quoteButton(turnSections()[2]));
    expect(cards()).toEqual(["First part", "Second part", "Third part"]);

    fireEvent.click(removeButtons()[1]);
    expect(cards()).toEqual(["First part", "Third part"]);
    expect(field()).toHaveFocus();
    fireEvent.change(field(), { target: { value: "both" } });
    fireEvent.click(sendButton());
    await tick();

    expect(send.mock.calls).toMatchObject([[{ text: "> First part\n\n> Third part\n\nboth" }]]);
  });

  it("shows a long quote short, and keeps all of it", async () => {
    const long = Array.from({ length: 40 }, (_, i) => `Line ${i} of a long answer`).join("\n");
    await writeAnswer(long);
    await show();
    await clickQuote(quoteButton(turnSections()[0]));

    const card = document.querySelector<HTMLElement>("[data-region=draft-quotes] blockquote")!;
    expect(card.className).toContain("line-clamp-2");
    expect(card.textContent).toBe(long);
  });

  it("survives a reload, and a draft stored before quotes existed still loads", async () => {
    await writeAnswer("Kept words");
    await show();
    await clickQuote(quoteButton(turnSections()[0]));
    fireEvent.change(field(), { target: { value: "my reply" } });
    cleanup();

    await show();
    expect(cards()).toEqual(["Kept words"]);
    expect(field()).toHaveValue("my reply");

    cleanup();
    const key = Object.keys(window.localStorage).find((k) => k.startsWith("chat.draft."))!;
    window.localStorage.setItem(key, JSON.stringify({ text: "an old draft", files: [], at: 1 }));
    await show();
    expect(cards()).toEqual([]);
    expect(field()).toHaveValue("an old draft");
  });

  it("a message taken back comes back with its quote as a card, before what was typed since", async () => {
    server.state = state(1, { working: "yes", queue: [{ messageId: "q", origin: "operator", state: "starting", text: "cut", chars: 9 }] });
    transport = server.transport({ retract: async (id) => {
      server.state = state(2, { working: "yes" });
      return { messageId: id, text: "> the quote\n\nthe whole", attachments: [] };
    } });
    await show();
    fireEvent.change(field(), { target: { value: "typed since" } });
    fireEvent.click(screen.getByRole("button", { name: "Take back" }));
    await tick();

    expect(cards()).toEqual(["the quote"]);
    expect(field()).toHaveValue("the whole\n\ntyped since");
  });

  it("a message that could not be sent comes back with its quote as a card", async () => {
    transport = server.transport({ send: async () => { throw new Refused(400, "too_long"); } });
    await writeAnswer("Quoted words");
    await show();
    await clickQuote(quoteButton(turnSections()[0]));
    fireEvent.change(field(), { target: { value: "reply" } });
    fireEvent.click(sendButton());
    await tick();

    fireEvent.click(screen.getByRole("button", { name: en.conversation.message.edit }));
    await tick();

    expect(cards()).toEqual(["Quoted words"]);
    expect(field()).toHaveValue("reply");
  });

  it("with a question open the quoted text is nobody's answer by itself, and as the answer it keeps its quote", async () => {
    const reply = vi.fn(async (..._: unknown[]) => {});
    transport = server.transport({ answer: reply });
    await writeAnswer("Earlier answer");
    server.write("m2", said("next", "y"));
    server.write("t2", turn("running", { message: "y" }), { turn: "T2" });
    server.write("q", { kind: "request", type: "question", status: "open", message: "Which one?", schema: { type: "object", properties: { say: { type: "string" } }, required: [] } } as EntryEvent, { turn: "T2" });
    await show();
    await clickQuote(quoteButton(turnSections()[0]));
    fireEvent.change(field(), { target: { value: "this one" } });

    expect(screen.getByText(en.conversation.composer.begunBefore)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en.conversation.composer.sendAsAnswer }));
    await tick();

    expect(reply.mock.calls).toEqual([["q", "accept", { say: "> Earlier answer\n\nthis one" }, null]]);
  });
});

it("removing a quote with mouse or keyboard gives the focus to the field", async () => {
  vi.stubGlobal("matchMedia", (q: string) => ({ matches: q.includes("pointer: fine"), addEventListener() {}, removeEventListener() {} }));
  await writeAnswer("Some answer");
  await show();
  await clickQuote(quoteButton(turnSections()[0]));
  act(() => removeButtons()[0].focus());
  fireEvent.click(removeButtons()[0]);
  await tick();
  expect(field()).toHaveFocus();
});

describe("a sent message with a quote", () => {
  const bubble = () => document.querySelector<HTMLElement>("article[data-message]")!;

  it("a message cut inside its quote says there that there was more", async () => {
    server.state = state(1, { queue: [{ messageId: "q", origin: "operator", state: "queued", text: "> First\n> sec", chars: 900 }] });
    await show();
    expect(bubble().querySelector("blockquote")).toHaveTextContent("First sec …");
  });

  it("shows the quote as a quote above the operator's own words, without '>' characters", async () => {
    server.write("m", said("> First\n> second\n\nmy reply", "x"));
    await show();

    const quote = within(bubble()).getByText("First second");
    expect(quote.closest("blockquote")).not.toBeNull();
    expect(within(bubble()).getByText("my reply")).toBeInTheDocument();
    expect(bubble()).not.toHaveTextContent(">");
  });

  it("a long quote can be opened and closed", async () => {
    vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) { return this.hasAttribute("data-quote-text") ? 200 : 0; });
    server.write("m", said("> one\n> two\n> three\n\nreply", "x"));
    await show();

    const open = within(bubble()).getByRole("button", { name: /one/ });
    expect(open).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(open);
    expect(open).toHaveAttribute("aria-expanded", "true");
    expect(open.closest("blockquote")).toHaveTextContent("one two three");
  });

  it("leaves a '>' further down in the operator's own text as it was written", async () => {
    server.write("m", said("Note:\n> keep this", "x"));
    await show();

    expect(bubble().querySelector("blockquote")).toBeNull();
    expect(bubble().querySelector("p")!.textContent).toBe("Note:\n> keep this");
  });

  it("copying gives what was sent", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    server.write("m", said("> quoted\n\nmine", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a", answer("ok"), { turn: "T" });
    await show();

    fireEvent.click(within(bubble()).getByRole("button", { name: en.conversation.actions.copy }));
    await tick();

    expect(writeText).toHaveBeenCalledWith("> quoted\n\nmine");
  });
});
