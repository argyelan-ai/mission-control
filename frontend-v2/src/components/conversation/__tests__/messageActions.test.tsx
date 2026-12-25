/**
 * The action row under a message in the new conversation view: copy and the
 * time. Answers copy all their Markdown; the operator's message copies its
 * whole text; the newest finished answer is always shown, older rows reveal on
 * focus, hover or a tap.
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, answer, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { MessageItem } from "@/lib/chatCore/timeline";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));

vi.unmock("next-intl");
const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { SentMessage } = await import("../OperatorMessage");

function stubClipboard(writeText: (text: string) => Promise<void>) {
  const spy = vi.fn(writeText);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: spy } });
  return spy;
}

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  window.getSelection()?.removeAllRanges();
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
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
  delete (document as unknown as { execCommand?: unknown }).execCommand;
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
const rowIn = (el: HTMLElement) => within(el).getByTestId("message-actions") as HTMLElement;

async function clickCopy(row: HTMLElement, button?: HTMLElement) {
  const copy = button ?? within(row).getByRole("button", { name: en.conversation.actions.copy });
  await act(async () => {
    fireEvent.click(copy);
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("actions under an answer", () => {
  it("copies all answers of a turn, in order, exactly as written", async () => {
    const spy = stubClipboard(async () => {});
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a1", answer("First **bold**"), { turn: "T" });
    server.write("a2", answer("Second\n\n- item"), { turn: "T" });
    await show();

    const row = rowIn(turnSections()[0]);
    await clickCopy(row);
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith("First **bold**\n\nSecond\n\n- item");
  });

  it("shows no action row while the turn is still running", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    server.write("a", answer("Still writing"), { turn: "T" });
    await show();

    expect(within(turnSections()[0]).queryByTestId("message-actions")).toBeNull();
  });

  it("says when the answer was finished, not when its turn began", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x", ended_at: stamp(50) }), { turn: "T" });
    server.write("a", answer("Answer"), { turn: "T" });
    await show();

    expect(rowIn(turnSections()[0]).querySelector("time")).toHaveAttribute("dateTime", stamp(50));
  });

  it("keeps the row of the last finished answer in sight while the next turn runs", async () => {
    server.write("m1", said("first", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("Finished answer"), { turn: "T1" });
    server.write("m2", said("second", "y"));
    server.write("t2", turn("running", { message: "y" }), { turn: "T2" });
    server.write("a2", answer("Growing answer"), { turn: "T2" });
    await show();

    expect(rowIn(turnSections()[0])).toHaveAttribute("data-shown", "true");
  });

  it("does not build the answer anew when its turn ends", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    server.write("a", answer("Still the same words"), { turn: "T" });
    await show();
    const words = screen.getByText("Still the same words");

    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    await tick(5_000);
    expect(rowIn(turnSections()[0])).toBeInTheDocument();
    expect(screen.getByText("Still the same words")).toBe(words);
  });

  it("keeps an older answer row hidden but reachable, and shows it on keyboard focus", async () => {
    server.write("m1", said("first", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("Old answer"), { turn: "T1" });
    server.write("m2", said("second", "y"));
    server.write("t2", turn("ended", { message: "y" }), { turn: "T2" });
    server.write("a2", answer("New answer"), { turn: "T2" });
    await show();

    const [oldTurn, newTurn] = turnSections();
    const oldRow = rowIn(oldTurn);
    const newRow = rowIn(newTurn);
    expect(oldRow).toHaveAttribute("data-shown", "false");
    expect(newRow).toHaveAttribute("data-shown", "true");
    expect(oldRow.classList.contains("opacity-0")).toBe(true);
    expect(oldRow.classList.contains("hidden")).toBe(false);

    const oldButton = within(oldRow).getByRole("button", { name: en.conversation.actions.copy });
    act(() => oldButton.focus());
    await tick(0);
    expect(rowIn(oldTurn)).toHaveAttribute("data-shown", "true");
    expect(rowIn(oldTurn).classList.contains("opacity-0")).toBe(false);
  });

  it("shows the tick only after the copy succeeded, and only for two seconds", async () => {
    let finish!: () => void;
    stubClipboard(() => new Promise<void>((resolve) => { finish = resolve; }));
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a", answer("Answer"), { turn: "T" });
    await show();

    const row = rowIn(turnSections()[0]);
    const button = within(row).getByRole("button", { name: en.conversation.actions.copy });
    fireEvent.click(button);
    expect(row.querySelector(".tabler-icon-check")).toBeNull();
    expect(within(row).getByRole("status")).toHaveTextContent("");

    await act(async () => {
      finish();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(row.querySelector(".tabler-icon-check")).not.toBeNull();
    expect(within(row).getByRole("status")).toHaveTextContent(en.conversation.actions.copied);

    act(() => { vi.advanceTimersByTime(2_000); });
    expect(row.querySelector(".tabler-icon-check")).toBeNull();
    expect(within(row).getByRole("status")).toHaveTextContent("");
  });

  it("says copying is not possible here for four seconds, and never shows a tick", async () => {
    stubClipboard(async () => { throw new Error("denied"); });
    (document as unknown as { execCommand: () => boolean }).execCommand = () => false;
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a", answer("Answer"), { turn: "T" });
    await show();

    const row = rowIn(turnSections()[0]);
    await clickCopy(row);
    const status = within(row).getByRole("status");
    expect(row.querySelector(".tabler-icon-check")).toBeNull();
    expect(row.querySelector(".tabler-icon-copy")).not.toBeNull();
    expect(status).toHaveTextContent(en.conversation.actions.copyFailed);
    expect(status.className).not.toContain("sr-only");

    act(() => { vi.advanceTimersByTime(4_000); });
    expect(within(row).getByRole("status")).toHaveTextContent("");
    expect(within(row).getByRole("status").className).toContain("sr-only");
  });
});

describe("keyboard", () => {
  it("has one tab stop in the rows of older messages, not two per message", async () => {
    server.write("m1", said("first", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("Old answer"), { turn: "T1" });
    server.write("m2", said("second", "y"));
    server.write("t2", turn("ended", { message: "y" }), { turn: "T2" });
    server.write("a2", answer("New answer"), { turn: "T2" });
    await show();

    const rows = [...document.querySelectorAll<HTMLElement>('[data-testid="message-actions"]')];
    const stops = rows.flatMap((r) => [...r.querySelectorAll("button")]).filter((b) => b.tabIndex >= 0);
    // Only the row that is shown (the newest answer) can be tabbed to.
    expect(rows.filter((r) => r.dataset.shown === "true")).toHaveLength(1);
    expect(stops.every((b) => b.closest<HTMLElement>('[data-testid="message-actions"]')!.dataset.shown === "true")).toBe(true);
  });

  it("walks from the newest row to the older ones with the arrow keys, and shows the one it lands on", async () => {
    server.write("m1", said("first", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("Old answer"), { turn: "T1" });
    server.write("m2", said("second", "y"));
    server.write("t2", turn("ended", { message: "y" }), { turn: "T2" });
    server.write("a2", answer("New answer"), { turn: "T2" });
    await show();

    const rows = () => [...document.querySelectorAll<HTMLElement>('[data-testid="message-actions"]')];
    const newest = rows()[rows().length - 1];
    const button = within(newest).getByRole("button", { name: en.conversation.actions.copy });
    act(() => button.focus());
    fireEvent.keyDown(button, { key: "ArrowUp" });
    await tick(0);
    const upper = rows()[rows().length - 2];
    expect(upper.contains(document.activeElement)).toBe(true);
    expect(upper).toHaveAttribute("data-shown", "true");
    fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
    await tick(0);
    expect(rows()[rows().length - 1].contains(document.activeElement)).toBe(true);
  });
});

describe("actions under the operator's message", () => {
  it("has no action row under a queued message", async () => {
    server.state = state(1, {
      working: "yes",
      queue: [{ messageId: "q", origin: "operator", state: "queued", text: "waiting", chars: 7 }],
    });
    await show();

    expect(screen.getByText("waiting")).toBeInTheDocument();
    expect(screen.queryByTestId("message-actions")).toBeNull();
  });

  it("copies the whole text of a long operator message, not only what is clamped", async () => {
    const spy = stubClipboard(async () => {});
    const long = `Start\n\n${"line\n".repeat(400)}End`;
    server.write("m", said(long, "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    await show();

    const article = document.querySelector("article")!;
    const row = rowIn(article);
    expect(row).toHaveAttribute("data-shown", "false");
    fireEvent.click(article.querySelector("p")!);
    expect(rowIn(article)).toHaveAttribute("data-shown", "true");
    await clickCopy(rowIn(article));
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith(long);
  });

  it("stands in the gap to the answer, but never on a line that says what became of the message", async () => {
    server.write("m1", said("fine", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("Answer"), { turn: "T1" });
    server.write("m2", said("broke off", "y"));
    server.write("t2", turn("ended", { message: "y", reason: "error" }), { turn: "T2" });
    await show();

    const [fine, broken] = [...document.querySelectorAll("article")].map((a) => rowIn(a).parentElement!);
    expect(within(broken.closest("article")!).getByText(en.conversation.message.broken, { exact: false })).toBeInTheDocument();
    expect(fine.className).toContain("-mb-6");
    expect(broken.className).not.toContain("-mb-6");
  });

  it("paints its row above the content that is pulled up over it, so the whole button takes a tap", async () => {
    server.write("m1", said("fine", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("Answer"), { turn: "T1" });
    await show();

    const row = rowIn(document.querySelector("article")!);
    // -mb-6 lets the answer start under the row; a later sibling paints over
    // an unpositioned row and ate the lower 11 px of the 44 px button.
    expect(row.parentElement!.className).toContain("-mb-6");
    expect(row.classList.contains("relative")).toBe(true);
  });

  it("offers no copy button when only the beginning of the message is known", async () => {
    const item = {
      id: "i",
      nativeRef: null,
      type: "message",
      key: "k",
      at: { ts: stamp(2), seq: 2 },
      messageId: "m",
      text: "Only the beginning",
      cut: true,
      attachments: [],
      status: { kind: "sent" },
    } as MessageItem;
    render(
      <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
        <SentMessage
          item={item}
          kept={false}
          resent={false}
          retrying={false}
          onRetry={() => {}}
          onTakeBack={async () => undefined}
          onPlanOff={async () => true}
        />
      </NextIntlClientProvider>,
    );

    expect(screen.getByTestId("message-actions")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: en.conversation.actions.copy })).toBeNull();
  });

  it("a tap on the operator's bubble opens and closes its action row", async () => {
    server.write("m", said("my words", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    await show();

    const article = document.querySelector("article")!;
    const words = within(article).getByText("my words");
    expect(rowIn(article)).toHaveAttribute("data-shown", "false");
    fireEvent.click(words);
    expect(rowIn(article)).toHaveAttribute("data-shown", "true");
    fireEvent.click(words);
    expect(rowIn(article)).toHaveAttribute("data-shown", "false");
  });

  it("a tap does nothing while text is selected", async () => {
    server.write("m", said("my words", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    await show();

    const article = document.querySelector("article")!;
    const words = within(article).getByText("my words");
    const range = document.createRange();
    range.selectNodeContents(words);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent.click(words);
    expect(rowIn(article)).toHaveAttribute("data-shown", "false");
    window.getSelection()?.removeAllRanges();
  });

  it("a tap on a link or a code block does not toggle the row", async () => {
    server.write("m1", said("first", "x"));
    server.write("t1", turn("ended", { message: "x" }), { turn: "T1" });
    server.write("a1", answer("See [docs](https://example.com) and\n\n```\ncode\n```"), { turn: "T1" });
    server.write("m2", said("second", "y"));
    server.write("t2", turn("ended", { message: "y" }), { turn: "T2" });
    server.write("a2", answer("New answer"), { turn: "T2" });
    await show();

    const oldTurn = turnSections()[0];
    fireEvent.click(within(oldTurn).getByRole("link", { name: /docs/ }));
    expect(rowIn(oldTurn)).toHaveAttribute("data-shown", "false");
    fireEvent.click(oldTurn.querySelector("pre")!);
    expect(rowIn(oldTurn)).toHaveAttribute("data-shown", "false");
    fireEvent.click(within(oldTurn).getByText(/See/).firstChild!);
    expect(rowIn(oldTurn)).toHaveAttribute("data-shown", "true");
  });
});

describe("German texts", () => {
  it("has the German catalog values", () => {
    expect(de.conversation.actions.copy).toBe("Kopieren");
    expect(de.conversation.actions.copied).toBe("Kopiert");
    expect(de.conversation.actions.copyFailed).toBe("Kopieren ist hier nicht möglich"); // lang-de-ok
  });

  it("shows the German copy label and success word on a German screen", async () => {
    stubClipboard(async () => {});
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a", answer("Antwort"), { turn: "T" });
    await show("de");

    const row = rowIn(turnSections()[0]);
    const button = within(row).getByRole("button", { name: de.conversation.actions.copy });
    expect(button).toHaveAttribute("aria-label", de.conversation.actions.copy);
    await clickCopy(row, button);
    expect(within(row).getByRole("status")).toHaveTextContent(de.conversation.actions.copied);
  });

  it("names a failed copy in German on a German screen", async () => {
    stubClipboard(async () => { throw new Error("denied"); });
    (document as unknown as { execCommand: () => boolean }).execCommand = () => false;
    server.write("m", said("go", "x"));
    server.write("t", turn("ended", { message: "x" }), { turn: "T" });
    server.write("a", answer("Antwort"), { turn: "T" });
    await show("de");

    const row = rowIn(turnSections()[0]);
    await clickCopy(row, within(row).getByRole("button", { name: de.conversation.actions.copy }));
    expect(within(row).getByRole("status")).toHaveTextContent(de.conversation.actions.copyFailed);
  });
});
