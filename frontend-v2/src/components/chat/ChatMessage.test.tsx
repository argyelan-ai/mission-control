import { describe, it, expect, afterEach, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChatMessage, USER_CLAMP_MAX_PX } from "./ChatMessage";
import { splitAttachments } from "./attachments";
import { ChatQuoteContext } from "./chatQuote";
import type { MessageEvent } from "@/lib/chatTypes";

// Real implementation, only counted: the attachment parser must not run at all
// where its result is never read (see test further below).
vi.mock("./attachments", async () => {
  const actual = await vi.importActual<typeof import("./attachments")>("./attachments");
  return { ...actual, splitAttachments: vi.fn(actual.splitAttachments) };
});

/** jsdom reports 0 for every layout metric, so the clamp can never see an
 *  overflow on its own. Standing in for scrollHeight is the only way to test
 *  the branch that matters — and mirrors what a long dispatch brief does. */
function stubScrollHeight(px: number) {
  const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollHeight");
  Object.defineProperty(HTMLElement.prototype, "scrollHeight", { configurable: true, get: () => px });
  return () => {
    if (original) Object.defineProperty(HTMLElement.prototype, "scrollHeight", original);
    else delete (HTMLElement.prototype as unknown as Record<string, unknown>).scrollHeight;
  };
}

function mkEvent(overrides: Partial<MessageEvent> = {}): MessageEvent {
  return {
    kind: "message",
    uuid: "u1",
    ts: "2026-08-15T10:00:00Z",
    role: "assistant",
    text: "Hello there",
    model: "claude-sonnet-5",
    sidechain: false,
    ...overrides,
  };
}

describe("ChatMessage", () => {
  it("renders a user row with the 'Du' label", () => {
    render(<ChatMessage ev={mkEvent({ role: "user", text: "Mach mal X" })} />);
    expect(screen.getByText("You")).toBeInTheDocument();
    expect(screen.getByText("Mach mal X")).toBeInTheDocument();
  });

  it("renders an assistant row without the 'Du' label", () => {
    render(<ChatMessage ev={mkEvent({ role: "assistant", text: "Erledigt." })} />);
    expect(screen.queryByText("You")).not.toBeInTheDocument();
    expect(screen.getByText("Erledigt.")).toBeInTheDocument();
  });

  it("keeps the 'Du' attribution available to screen readers only", () => {
    // The right-aligned bubble carries the speaker visually; a visible label
    // would repeat it. Screen readers can't hear alignment, so the text stays.
    render(<ChatMessage ev={mkEvent({ role: "user", text: "Mach mal X" })} />);
    expect(screen.getByText("You")).toHaveClass("sr-only");
  });

  it("hides the model name by default", () => {
    render(<ChatMessage ev={mkEvent({ model: "claude-sonnet-5" })} />);
    expect(screen.queryByText("claude-sonnet-5")).not.toBeInTheDocument();
  });

  it("shows the model name when the caller flags it as a change", () => {
    render(<ChatMessage ev={mkEvent({ model: "claude-sonnet-5" })} showModel />);
    expect(screen.getByText("claude-sonnet-5")).toBeInTheDocument();
  });

  it("shows no model line for a flagged message that carries no model", () => {
    render(<ChatMessage ev={mkEvent({ model: null, text: "Ohne Modell" })} showModel />);
    expect(screen.getByText("Ohne Modell")).toBeInTheDocument();
  });

  it("renders markdown content: bold as <strong>", () => {
    render(<ChatMessage ev={mkEvent({ text: "Das ist **wichtig**." })} />); // lang-de-ok
    const strong = screen.getByText("wichtig");
    expect(strong.tagName).toBe("STRONG");
  });

  it("renders fenced code blocks as a block-level <code> (mirrors MemoryPage styling)", () => {
    render(<ChatMessage ev={mkEvent({ text: "```js\nconst x = 1;\n```" })} />);
    const code = screen.getByText((_, el) => el?.tagName === "CODE" && !!el.textContent?.includes("const x = 1;"));
    expect(code.className).toContain("block");
  });

  // ── User bubble: clamp + compact register ─────────────────────────────────
  describe("long user messages", () => {
    let restore: (() => void) | null = null;

    afterEach(() => {
      restore?.();
      restore = null;
    });

    function renderUser(text: string) {
      return render(<ChatMessage ev={mkEvent({ role: "user", text })} />);
    }

    it("leaves a short message unclamped and offers no expander", () => {
      restore = stubScrollHeight(60);
      renderUser("Kurzer Auftrag");
      expect(screen.getByTestId("user-message-content")).toHaveAttribute("data-clamped", "false");
      expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
    });

    it("clamps a long dispatch brief and offers an expander", () => {
      restore = stubScrollHeight(USER_CLAMP_MAX_PX * 4);
      renderUser("# Auftrag\n\nSehr langer Brief …");
      const content = screen.getByTestId("user-message-content");
      expect(content).toHaveAttribute("data-clamped", "true");
      expect(content.style.maxHeight).toBe(`${USER_CLAMP_MAX_PX}px`);
      expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
    });

    it("expands and collapses again on the expander", async () => {
      restore = stubScrollHeight(USER_CLAMP_MAX_PX * 4);
      const user = userEvent.setup();
      renderUser("# Auftrag\n\nSehr langer Brief …");

      await user.click(screen.getByRole("button", { name: "Show more" }));
      expect(screen.getByTestId("user-message-content")).toHaveAttribute("data-clamped", "false");

      await user.click(screen.getByRole("button", { name: "Show less" }));
      expect(screen.getByTestId("user-message-content")).toHaveAttribute("data-clamped", "true");
    });

    it("reports nothing hidden while the element cannot be measured (hidden pane)", () => {
      restore = stubScrollHeight(0);
      renderUser("# Auftrag\n\nSehr langer Brief …");
      expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
    });

    it("flattens headings inside a user bubble to one body-weight step", () => {
      restore = stubScrollHeight(60);
      renderUser("# Grosse Überschrift"); // lang-de-ok
      const heading = screen.getByText("Grosse Überschrift"); // lang-de-ok
      expect(heading.className).toContain("text-[14px]");
      expect(heading.className).not.toContain("text-lg");
    });

    it("keeps the assistant's own headings at document scale", () => {
      render(<ChatMessage ev={mkEvent({ role: "assistant", text: "# Grosse Überschrift" })} />); // lang-de-ok
      expect(screen.getByText("Grosse Überschrift").className).toContain("text-lg"); // lang-de-ok
    });
  });
});

// ══════════════════════════════════════════════════════════════════════════
// Attachments in the history (2026-08-19)
// ══════════════════════════════════════════════════════════════════════════

describe("ChatMessage — attachments", () => {
  function mkUserMsg(text: string) {
    return { kind: "message", role: "user", uuid: "u1", ts: "2026-08-19T10:00:00Z", text } as never;
  }

  it("shows no raw path, but a tile", () => {
    render(<ChatMessage ev={mkUserMsg("Was siehst du?\n[Anhang: /Users/x/.mc/references/chat/rex/2026-08/abc-foto.pdf]")} />);

    expect(screen.getByText("Was siehst du?")).toBeTruthy();
    expect(screen.queryByText(/\[Anhang:/)).toBeNull();
    expect(screen.getByTestId("attachment-card")).toBeTruthy();
  });

  it("shows a message that consists ONLY of an attachment", () => {
    render(<ChatMessage ev={mkUserMsg("[Anhang: /Users/x/.mc/references/chat/rex/2026-08/abc-plan.pdf]")} />);
    expect(screen.getByTestId("attachment-card")).toBeTruthy();
  });

  it("leaves an ordinary message unchanged", () => {
    render(<ChatMessage ev={mkUserMsg("ganz normaler Text")} />);
    expect(screen.getByText("ganz normaler Text")).toBeTruthy();
    expect(screen.queryByTestId("attachment-card")).toBeNull();
  });
});

describe("ChatMessage — Teamkollegen-Nachricht", () => {
  it("renders a teammate turn WITH a source as an event card", () => {
    render(
      <ChatMessage
        ev={mkEvent({ role: "teammate", teammate: "task-1.md", text: "brief", source: { kind: "task", title: "Beweis" } })}
      />,
    );
    expect(screen.getByTestId("event-card")).toBeTruthy();
    expect(screen.queryByTestId("teammate-row")).toBeNull();
  });

  it("marks the event card live only when told so", () => {
    const ev = mkEvent({ role: "teammate", teammate: "task-1.md", text: "brief", source: { kind: "task", title: "Beweis" } });
    const { rerender } = render(<ChatMessage ev={ev} />);
    expect(screen.getByTestId("event-card")).toHaveAttribute("data-live", "false");
    rerender(<ChatMessage ev={ev} live />);
    expect(screen.getByTestId("event-card")).toHaveAttribute("data-live", "true");
  });

  it("keeps the plain teammate row when the parser claimed no source", () => {
    render(<ChatMessage ev={mkEvent({ role: "teammate", teammate: null, source: null, text: "x" })} />);
    expect(screen.getByTestId("teammate-row")).toBeTruthy();
    expect(screen.queryByTestId("event-card")).toBeNull();
  });

  function mkTeammate(text: string, teammate: string | null = "qwen-research") {
    return { kind: "message", role: "teammate", teammate, uuid: "t1",
             ts: "2026-08-19T10:00:00Z", text, model: null, sidechain: false } as never;
  }

  it("does not look like a message from the operator", () => {
    render(<ChatMessage ev={mkTeammate("fertig")} />);
    // The right-aligned bubble is reserved for the operator.
    expect(screen.queryByText("You")).toBeNull();
    expect(screen.getByTestId("teammate-row")).toBeTruthy();
  });

  it("names the sender", () => {
    render(<ChatMessage ev={mkTeammate("fertig")} />);
    expect(screen.getByText(/qwen-research/)).toBeTruthy();
  });

  it("claims no sender when there was none", () => {
    render(<ChatMessage ev={mkTeammate("fertig", null)} />);
    expect(screen.getByTestId("teammate-row")).toBeTruthy();
    expect(screen.queryByText(/qwen-research/)).toBeNull();
  });

  // Operator screenshot 2026-09-04: the injected task (@task-….md, 2000
  // characters of operating card) stood as a wall in the history. It gets the same
  // collapse mechanism as a long task in the operator bubble.
  describe("Fold for long payloads", () => {
    let restore: (() => void) | undefined;
    afterEach(() => { restore?.(); restore = undefined; });

    it("leaves a short acknowledgement open", () => {
      restore = stubScrollHeight(40);
      render(<ChatMessage ev={mkTeammate("fertig")} />);
      expect(screen.getByTestId("teammate-text")).toHaveAttribute("data-clamped", "false");
      expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
    });

    it("collapses a long payload and offers the expander", () => {
      restore = stubScrollHeight(USER_CLAMP_MAX_PX * 4);
      render(<ChatMessage ev={mkTeammate("@/home/agent/.omp/tasks/task-1.md\n# Operating Card\n…", "task-1.md")} />);
      expect(screen.getByTestId("teammate-text")).toHaveAttribute("data-clamped", "true");
      expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
    });
  });

  it("shows the content", () => {
    render(<ChatMessage ev={mkTeammate("Recherche fertig: 128 GB")} />);
    expect(screen.getByText(/128 GB/)).toBeTruthy();
  });

  it("does not run the attachment parser at all", () => {
    // `splitAttachments` ran for EVERY message — full split("\n"),
    // regex per line, join. The result is only read in the operator branch.
    // ChatMessage is not memoised, so this occurred on every stream tick
    // for every visible line.
    const spy = vi.mocked(splitAttachments);
    spy.mockClear();
    render(<ChatMessage ev={mkTeammate("fertig")} />);
    expect(spy).not.toHaveBeenCalled();

    spy.mockClear();
    render(<ChatMessage ev={mkEvent({ role: "assistant", text: "Antwort" })} />);
    expect(spy).not.toHaveBeenCalled();

    // For the operator branch it must keep running — otherwise the
    // attachment tiles disappear.
    spy.mockClear();
    render(<ChatMessage ev={mkEvent({ role: "user", text: "Text" })} />);
    expect(spy).toHaveBeenCalled();
  });
});

/**
 * Operator finding 2026-09-01 ("my message hangs"): the own line
 * stood pale for 1-3 seconds after sending, until the transcript
 * mirrored it back. Measured, Claude Code writes the user turn only about
 * one second later, plus up to one second of polling — so the bubble is
 * dimmed exactly as long as the chat feels sluggish.
 *
 * The server acknowledged the delivery with 204; the message IS
 * on its way. Greying it out therefore says something false. The honest
 * warning stays: after ten seconds without confirmation the bubble is
 * marked (own test above).
 */
describe("Echo-Blase", () => {
  it("shows a just-sent message at full opacity", () => {
    const { container } = render(
      <ChatMessage ev={mkEvent({ role: "user", text: "hallo" })} echoStatus="pending" />,
    );
    const bubble = container.querySelector('[data-testid="echo-bubble"]') as HTMLElement;
    expect(bubble).not.toBeNull();
    expect(bubble.style.opacity === "" || Number(bubble.style.opacity) >= 1).toBe(true);
  });
});

describe("Horizontal wrap rule (operator 2026-09-15: chat is horizontally scrollable on the phone)", () => {
  it("renders long paths and inline code in the history", () => {
    // The width contract itself depends on real layout and is therefore
    // checked in `playwright/chat-transcript-width.mjs` (jsdom computes no
    // layout, a `scrollWidth` assertion would be ineffective here). Here
    // we only check that the content arrives at all.
    render(<ChatMessage ev={mkEvent({ role: "assistant", text: "Antwort mit /tmp/sehr/langer/pfad/ohne/leerzeichen/bis/ans/ende.txt" })} />); // lang-de-ok
    expect(screen.getByText(/ohne\/leerzeichen\/bis/)).toBeTruthy();
  });

  it("renders inline code and links unchanged", () => {
    render(<ChatMessage ev={mkEvent({ role: "assistant", text: "Siehe `src/komponente/SehrLangerName.tsx` und https://example.com/ein/sehr/langer/pfad" })} />); // lang-de-ok
    expect(screen.getByText(/SehrLangerName/).tagName).toBe("CODE");
    expect(screen.getByRole("link")).toBeTruthy();
  });
});

describe("ChatMessage — passed on by the live voice (voice PR 2)", () => {
  const NOTE =
    "(Voice transcript: the operator is speaking to you through MC's voice; it may contain mis-hearings. The Wortlaut line is what the operator actually said. Phrases like \"pass on to <you>\" / \"gib an <dich> weiter\" / \"sag <dir>\" mean this request is for you: do it yourself, never forward it to another agent unless the operator names a different one. Keep the reply short; report success only when it is real.)";

  it("shows the 'by voice' label and the operator's own words, hides marker and agent note", () => {
    const text = `[per Stimme] Schreib Y in die Notiz\nWortlaut: „und schreib noch Y in die Notiz“\n${NOTE}`; // lang-de-ok
    render(<ChatMessage ev={mkEvent({ role: "user", text })} />);
    expect(screen.getByTestId("voice-label")).toHaveTextContent("by voice");
    expect(screen.getByText("Schreib Y in die Notiz")).toBeInTheDocument();
    expect(screen.getByTestId("voice-verbatim")).toHaveTextContent("Your words: „und schreib noch Y in die Notiz“"); // lang-de-ok
    expect(screen.queryByText(/\[per Stimme\]/)).toBeNull();
    expect(screen.queryByText(/Voice transcript:/)).toBeNull();
  });

  it("labels a queued (mid-turn) voice echo too", () => {
    const text = `[per Stimme] Mach die Tests\n${NOTE}`;
    render(<ChatMessage ev={mkEvent({ role: "user", text })} echoStatus="queued" />);
    expect(screen.getByTestId("voice-label")).toBeInTheDocument();
    expect(screen.queryByTestId("voice-verbatim")).toBeNull();
  });

  it("a typed message that only mentions the marker stays a typed message", () => {
    render(<ChatMessage ev={mkEvent({ role: "user", text: "was heisst [per Stimme] im Chat?" })} />);
    expect(screen.queryByTestId("voice-label")).toBeNull();
  });
});

describe("ChatMessage — quote a reply", () => {
  afterEach(() => {
    window.getSelection()?.removeAllRanges();
  });

  it("offers no quote button without a composer to quote into", () => {
    render(<ChatMessage ev={mkEvent({ text: "Antwort" })} />);
    expect(screen.queryByTestId("quote-reply")).toBeNull();
  });

  it("quotes the whole assistant message when nothing is selected", async () => {
    const onQuote = vi.fn();
    render(
      <ChatQuoteContext.Provider value={onQuote}>
        <ChatMessage ev={mkEvent({ text: "Line one\n\nLine two" })} />
      </ChatQuoteContext.Provider>,
    );
    const button = screen.getByTestId("quote-reply");
    expect(button).toHaveAttribute("aria-label", "Quote in reply");
    await userEvent.click(button);
    expect(onQuote).toHaveBeenCalledWith("Line one\n\nLine two");
  });

  it("quotes only the selected text when the selection lies inside this message", async () => {
    const onQuote = vi.fn();
    render(
      <ChatQuoteContext.Provider value={onQuote}>
        <ChatMessage ev={mkEvent({ text: "Alpha beta gamma" })} />
      </ChatQuoteContext.Provider>,
    );
    const node = screen.getByText("Alpha beta gamma").firstChild as Text;
    const range = document.createRange();
    range.setStart(node, 6);
    range.setEnd(node, 10);
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
    fireEvent.pointerDown(screen.getByTestId("quote-reply"));
    fireEvent.click(screen.getByTestId("quote-reply"));
    expect(onQuote).toHaveBeenCalledWith("beta");
  });

  it("ignores a selection in another message", () => {
    const onQuote = vi.fn();
    render(
      <ChatQuoteContext.Provider value={onQuote}>
        <p>outside text</p>
        <ChatMessage ev={mkEvent({ text: "Whole reply" })} />
      </ChatQuoteContext.Provider>,
    );
    const range = document.createRange();
    range.selectNodeContents(screen.getByText("outside text"));
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
    fireEvent.pointerDown(screen.getByTestId("quote-reply"));
    fireEvent.click(screen.getByTestId("quote-reply"));
    expect(onQuote).toHaveBeenCalledWith("Whole reply");
  });

  it("shows no quote button on the operator's own messages", () => {
    render(
      <ChatQuoteContext.Provider value={vi.fn()}>
        <ChatMessage ev={mkEvent({ role: "user", text: "Mach mal" })} />
      </ChatQuoteContext.Provider>,
    );
    expect(screen.queryByTestId("quote-reply")).toBeNull();
  });
});
