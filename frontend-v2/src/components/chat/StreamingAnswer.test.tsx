import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { StreamingAnswer } from "./StreamingAnswer";
import { ChatMessage } from "./ChatMessage";
import { ChatQuoteContext } from "./chatQuote";
import type { MessageEvent } from "@/lib/chatTypes";

const RAF_TIMERS: Parameters<typeof vi.useFakeTimers>[0] = {
  toFake: ["setTimeout", "clearTimeout", "Date", "requestAnimationFrame", "cancelAnimationFrame", "performance"],
};

function setReducedMotion(reduced: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: reduced && query.includes("prefers-reduced-motion"),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      onchange: null,
      dispatchEvent: () => false,
    }),
  });
}

const wrap = (ui: React.ReactElement) => ui;

const shownText = () => screen.getByTestId("streaming-answer").textContent ?? "";

describe("StreamingAnswer", () => {
  beforeEach(() => setReducedMotion(false));
  afterEach(() => vi.useRealTimers());

  it("renders through the assistant markdown path: no label, no <pre>, real bold", () => {
    setReducedMotion(true);
    const { container } = render(wrap(<StreamingAnswer text={"This is **important** and good."} />));
    const row = screen.getByTestId("streaming-answer");
    expect(row).not.toHaveTextContent(/live preview/i);
    expect(container.querySelector("pre")).toBeNull();
    expect(row.querySelector("strong")).toHaveTextContent("important");
    expect(row).not.toHaveTextContent("**");
  });

  it("uses the same box and text classes as a finished assistant message", () => {
    setReducedMotion(true);
    const ev: MessageEvent = {
      kind: "message", uuid: "a1", ts: "2026-12-01T00:00:00Z", role: "assistant",
      text: "Hallo **Welt**", model: null, sidechain: false,
    };
    const { container: done } = render(wrap(<ChatMessage ev={ev} />));
    const { container: live } = render(wrap(<StreamingAnswer text="Hallo **Welt**" />));
    const doneRow = done.firstElementChild as HTMLElement;
    const liveRow = live.firstElementChild as HTMLElement;
    expect(liveRow.className).toBe(doneRow.className);
    expect((liveRow.firstElementChild as HTMLElement).className).toBe(
      (doneRow.querySelector("p")!.parentElement as HTMLElement).className,
    );
    expect(liveRow.querySelector("p")!.outerHTML).toBe(doneRow.querySelector("p")!.outerHTML);
  });

  it("neutralises a dangling bold marker mid-stream", () => {
    setReducedMotion(true);
    render(wrap(<StreamingAnswer text={"This is **important"} />));
    const row = screen.getByTestId("streaming-answer");
    expect(row).not.toHaveTextContent("**");
    expect(row.querySelector("strong")).toHaveTextContent("important");
  });

  it("reveals new text progressively, word by word, and reaches the full text", () => {
    vi.useFakeTimers(RAF_TIMERS);
    const first = "One two three four five six seven eight nine ten.";
    const { rerender } = render(wrap(<StreamingAnswer text={first} />));
    act(() => { vi.advanceTimersByTime(400); });
    expect(shownText()).toBe(first);

    const second = `${first} Eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen.`;
    rerender(wrap(<StreamingAnswer text={second} />));
    act(() => { vi.advanceTimersByTime(100); });
    const mid = shownText();
    expect(mid.length).toBeGreaterThan(first.length);
    expect(mid.length).toBeLessThan(second.length);
    // Whole words only — never half a word.
    expect(second.startsWith(mid)).toBe(true);
    expect(second[mid.length]).toMatch(/\s/);

    act(() => { vi.advanceTimersByTime(400); });
    expect(shownText()).toBe(second);
  });

  it("catches up faster when far behind (a big snapshot still lands within ~a tick)", () => {
    vi.useFakeTimers(RAF_TIMERS);
    const long = Array.from({ length: 400 }, (_, i) => `wort${i}`).join(" ");
    const { rerender } = render(wrap(<StreamingAnswer text="Start" />));
    act(() => { vi.advanceTimersByTime(400); });
    rerender(wrap(<StreamingAnswer text={`Start ${long}`} />));
    act(() => { vi.advanceTimersByTime(400); });
    expect(shownText()).toBe(`Start ${long}`);
  });

  it("keeps up with a snapshot every 0.1 s: never more than about one snapshot behind", () => {
    vi.useFakeTimers(RAF_TIMERS);
    let text = "Start";
    const { rerender } = render(wrap(<StreamingAnswer text={text} />));
    let previous = text;
    for (let i = 0; i < 20; i++) {
      previous = text;
      // A fast engine: ~20 words per snapshot (≈1 500 characters a second).
      text = `${text} ${Array.from({ length: 20 }, (_, k) => `w${i}x${k}`).join(" ")}`;
      rerender(wrap(<StreamingAnswer text={text} />));
      act(() => { vi.advanceTimersByTime(100); });
    }
    // Steady state: what the previous snapshot brought is on screen.
    expect(shownText().length).toBeGreaterThanOrEqual(previous.length);
    expect(text.startsWith(shownText())).toBe(true);
  });

  it("with prefers-reduced-motion shows the full text at once", () => {
    setReducedMotion(true);
    vi.useFakeTimers(RAF_TIMERS);
    const { rerender } = render(wrap(<StreamingAnswer text="Eins zwei" />));
    expect(shownText()).toBe("Eins zwei");
    rerender(wrap(<StreamingAnswer text="One two three four five six" />));
    expect(shownText()).toBe("One two three four five six");
  });

  it("reserves the quote button's space so the hand-off does not jump", () => {
    setReducedMotion(true);
    render(
      wrap(
        <ChatQuoteContext.Provider value={() => {}}>
          <StreamingAnswer text="Hallo" />
        </ChatQuoteContext.Provider>,
      ),
    );
    const spacer = screen.getByTestId("quote-reply-spacer");
    expect(spacer).toHaveAttribute("aria-hidden", "true");
    expect(spacer.className).toMatch(/min-h-11/);
    expect(screen.queryByTestId("quote-reply")).toBeNull();
  });
});
