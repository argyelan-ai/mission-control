/**
 * "Quote in reply" under an answer in the new conversation view: the selected
 * part when it lies inside the answer, else all of it, appended to the draft
 * without sending, with focus at the end and no extra render of finished turns.
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, answer, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";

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
  it("quotes the whole answer as Markdown with every line marked", async () => {
    await writeAnswer("First **bold**\n\nSecond line");
    await show();

    await clickQuote(quoteButton(turnSections()[0]));

    expect(field()).toHaveValue("> First **bold**\n>\n> Second line\n\n");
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

    expect(field()).toHaveValue("> beta\n\n");
  });

  it("quotes a part selected in an earlier answer of the same turn", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a1", answer("Early words"), { turn: "T" });
    server.write("a2", answer("Late words"), { turn: "T" });
    await show();
    window.getSelection()!.selectAllChildren(screen.getByText("Early words"));

    await clickQuote(quoteButton(turnSections()[0]));

    expect(field()).toHaveValue("> Early words\n\n");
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

    expect(field()).toHaveValue("> First answer\n\n");
  });

  it("keeps the words already in the field, in order, with exact empty lines", async () => {
    await writeAnswer("Line one\nLine two");
    await show();
    const box = field();
    fireEvent.change(box, { target: { value: "First thought\nstill here" } });

    await clickQuote(quoteButton(turnSections()[0]));

    expect(box).toHaveValue("First thought\nstill here\n\n> Line one\n> Line two\n\n");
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

    expect(field()).toHaveValue("> Quoted\n\n");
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
    expect(field()).toHaveValue("> Antwort\n\n");
  });
});
