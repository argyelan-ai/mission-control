/**
 * Copy under an agent's answer (operator wish 16.12.2026: "I miss the copy
 * button for the agent messages"). The button is always there — also where
 * quoting is not — copies the message's own markdown, and says "Copied" for
 * a moment (or that copying is not available, never silence).
 */
import { describe, it, expect, afterEach, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { ChatMessage } from "./ChatMessage";
import { COPIED_MS } from "./CopyMessageButton";
import { ChatQuoteContext } from "./chatQuote";
import type { MessageEvent } from "@/lib/chatTypes";

const MARKDOWN = "## Result\n\n- **fps** went from 38 to `42.5`\n- see [log](https://example.com/log)";

function mkEvent(overrides: Partial<MessageEvent> = {}): MessageEvent {
  return {
    kind: "message",
    uuid: "u1",
    ts: "2026-12-16T10:00:00Z",
    role: "assistant",
    text: MARKDOWN,
    model: null,
    sidechain: false,
    ...overrides,
  } as MessageEvent;
}

function stubClipboard(writeText: (text: string) => Promise<void>) {
  const spy = vi.fn(writeText);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: spy } });
  return spy;
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  // jsdom has no clipboard of its own: put it back to "none".
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
  delete (document as unknown as { execCommand?: unknown }).execCommand;
});

/** Click and let the clipboard promise settle. */
async function clickCopy() {
  await act(async () => {
    fireEvent.click(screen.getByTestId("copy-message"));
  });
}

describe("copy button under an agent message", () => {
  it("is there on every answer, with an accessible name, even without a quote target", () => {
    render(<ChatMessage ev={mkEvent()} />);
    const btn = screen.getByRole("button", { name: "Copy answer" });
    expect(btn).toHaveAttribute("data-testid", "copy-message");
    // A phone has no hover: a 44 px target that is always drawn.
    expect(btn.className).toMatch(/min-h-11/);
    expect(btn.className).toMatch(/min-w-11/);
    expect(btn.className).not.toMatch(/hidden|group-hover/);
  });

  it("stands next to the quote button in one action row", () => {
    render(
      <ChatQuoteContext.Provider value={() => {}}>
        <ChatMessage ev={mkEvent()} />
      </ChatQuoteContext.Provider>,
    );
    const row = screen.getByTestId("message-actions");
    const buttons = Array.from(row.querySelectorAll("button")).map((b) => b.dataset.testid);
    // Copy last: its "Copied" grows to the right and moves nothing.
    expect(buttons).toEqual(["quote-reply", "copy-message"]);
  });

  it("copies the message's markdown, exactly as written", async () => {
    const spy = stubClipboard(async () => {});
    render(<ChatMessage ev={mkEvent()} />);
    await clickCopy();
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith(MARKDOWN);
  });

  it("says 'Copied' after the tap, then goes quiet again", async () => {
    vi.useFakeTimers();
    stubClipboard(async () => {});
    render(<ChatMessage ev={mkEvent()} />);
    const status = screen.getByTestId("copy-message-status");
    expect(status).toHaveTextContent("");
    expect(status).toHaveAttribute("aria-live", "polite");
    await clickCopy();
    expect(status).toHaveTextContent("Copied");
    act(() => {
      vi.advanceTimersByTime(COPIED_MS + 10);
    });
    expect(status).toHaveTextContent("");
  });

  it("says copying is not available when the browser refuses — never a silent no-op", async () => {
    stubClipboard(async () => {
      throw new Error("denied");
    });
    // The legacy fallback refuses too.
    (document as unknown as { execCommand: () => boolean }).execCommand = () => false;
    render(<ChatMessage ev={mkEvent()} />);
    await clickCopy();
    expect(screen.getByTestId("copy-message-status")).toHaveTextContent("Copy not available");
  });

  it("the operator's own message has no copy button", () => {
    render(<ChatMessage ev={mkEvent({ role: "user", text: "hi" })} />);
    expect(screen.queryByTestId("copy-message")).toBeNull();
  });
});
