/**
 * "/compact" in a chat: while the agent summarises, the turn's head and the line
 * above the field say so, with a quiet blue sign instead of the white one; told
 * by the exact command, never by a harness. Afterwards one quiet line with the
 * figures the record carries, and nothing blue once it stopped or broke.
 */
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, answer, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { EntryEvent } from "@/lib/chatCore/types";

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
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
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
const head = () => document.querySelector<HTMLElement>("section[data-turn] button")!;
const line = () => document.querySelector<HTMLElement>("[data-region=working]");
/** The quiet blue sign: only where something is being summarised. */
const blue = () => document.querySelectorAll(".text-ui-info, .bg-ui-info").length;
const compaction = (more: object = {}): EntryEvent => ({ kind: "compaction", text: "Archived 65,762 chars of history", ...more }) as EntryEvent;

/** A turn begun by `text` that still runs. */
async function runs(text: string, locale: "en" | "de" = "en") {
  server.state = state(1, { working: "yes" });
  server.write("m", said(text, "x"));
  server.write("t", turn("running", { message: "x" }), { turn: "T" });
  await show(locale);
}

describe("compacting", () => {
  it("says 'Compacting' in the head and in the line above the field, with the clock and a blue sign", async () => {
    await runs("/compact");

    expect(head()).toHaveTextContent(en.conversation.turn.compacting);
    expect(head()).not.toHaveTextContent(en.conversation.turn.working);
    expect(line()).toHaveTextContent(/^Compacting · \d+:\d\d/);
    expect(head().querySelector(".text-ui-info")).not.toBeNull();
    expect(line()!.querySelector(".bg-ui-info")).not.toBeNull();
    expect(document.querySelectorAll(".text-ui-primary, .bg-ui-primary")).toHaveLength(0);
  });

  it("knows the command with words after it, and says it in German", async () => {
    await runs("/compact keep the plan", "de");

    expect(head()).toHaveTextContent(de.conversation.turn.compacting);
    expect(de.conversation.turn.compacting).toBe("Fasst zusammen"); // lang-de-ok
    expect(line()).toHaveTextContent(/^Fasst zusammen · \d+:\d\d/); // lang-de-ok
  });

  it.each(["please /compact later", "/compacting", "/compact-now", " Can you /compact?"])("a message that only mentions it is work as ever: %j", async (text) => {
    await runs(text);

    expect(head()).toHaveTextContent(en.conversation.turn.working);
    expect(line()).toHaveTextContent(/^Working · /);
    expect(blue()).toBe(0);
  });

  it("once the summary is there it is work again, and the end shows the figures quietly", async () => {
    await runs("/compact");
    server.write("c", compaction({ tokens_before: 29648, tokens_after: 23178 }), { turn: "T" });
    await tick();
    expect(head()).toHaveTextContent(en.conversation.turn.working);
    expect(blue()).toBe(0);

    server.write("a", answer("Compaction complete. Tokens: 29648 -> 23178 (saved 6470)."), { turn: "T" });
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.state = state(2);
    await tick();

    // In sight under the turn, not folded away in its chain.
    expect(screen.getByText("Compacted · 29,648 → 23,178 tokens")).toBeVisible();
    // The harness's sentence would say the same again: it is not drawn, the record keeps it.
    expect(screen.queryByText(/Compaction complete/)).toBeNull();
  });

  it.each([
    ["two answers after the summary", "/compact", ["Compaction complete.", "And one more thing."]],
    ["a summary the agent made by itself in a normal turn", "Go on with the plan.", ["Compaction complete."]],
  ])("the harness's words stay with %s", async (_, asked, answers) => {
    server.write("m", said(asked, "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("c", compaction({ tokens_before: 29648, tokens_after: 23178 }), { turn: "T" });
    answers.forEach((text, i) => server.write(`a${i}`, answer(text), { turn: "T" }));
    await show();

    for (const text of answers) expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("without figures in the record the line says only that it was summarised, and the harness's words stay", async () => {
    await runs("/compact");
    server.write("c", compaction(), { turn: "T" });
    server.write("a", answer("Compaction complete."), { turn: "T" });
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.state = state(2);
    await tick();

    expect(screen.getByText(en.conversation.step.summarised)).toBeVisible();
    expect(document.body).not.toHaveTextContent(/Compacted ·/);
    expect(screen.getByText("Compaction complete.")).toBeInTheDocument();
  });

  it("the German line has the German number form", async () => {
    server.write("m", said("/compact", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("c", compaction({ tokens_before: 29648, tokens_after: 23178 }), { turn: "T" });
    await show("de");

    expect(screen.getByText("Zusammengefasst · 29.648 → 23.178 Tokens")).toBeVisible(); // lang-de-ok
  });

  it.each([["stopped", "cancelled", en.conversation.turn.stoppedNoTime], ["broken", "error", en.conversation.turn.brokenNoTime]])("%s while compacting: nothing blue, and no claim that it was compacted", async (_, reason) => {
    await runs("/compact");
    server.write("t", turn("ended", { message: "x", reason, ended_at: undefined, ts: undefined }), { turn: "T" });
    server.state = state(2);
    await tick();

    expect(head()).not.toHaveTextContent(en.conversation.turn.compacting);
    expect(blue()).toBe(0);
    expect(document.body).not.toHaveTextContent(/Compacted|summarised/);
  });

  it("while the stop is on its way it is no longer blue", async () => {
    await runs("/compact");
    transport = server.transport();
    const stop = screen.getByRole("button", { name: en.conversation.composer.stop });
    await act(async () => {
      stop.click();
      await Promise.resolve();
    });

    expect(head()).toHaveTextContent(en.conversation.composer.stopping);
    expect(blue()).toBe(0);
  });
});
