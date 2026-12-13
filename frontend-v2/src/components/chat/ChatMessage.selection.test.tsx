import { describe, it, expect } from "vitest";
import { createEvent, fireEvent, render } from "@testing-library/react";
import { ChatMessage } from "./ChatMessage";
import { MarkdownContent } from "./MarkdownContent";
import type { MessageEvent } from "@/lib/chatTypes";

/**
 * Operator finding 13.12.2026: "text in the chat is hard to select and
 * therefore to copy" (phone and desktop).
 *
 * Root cause: MarkdownContent handed react-markdown a fresh element map on
 * every render, so every re-render of the chat (stream tick, poll) unmounted
 * and remounted the rendered message. A selection lives on DOM text nodes;
 * once they are replaced it is gone — under the finger on iOS, mid-drag on
 * desktop. Measured on main against the live backend: a selection in an idle
 * chat was wiped after ~7 s.
 */

const MD = "Intro with **bold** text.\n\n- item one\n- item two\n\n```\nnpm run dev\n```\n\nInline `code` here.";

function mkEvent(overrides: Partial<MessageEvent> = {}): MessageEvent {
  return {
    kind: "message",
    uuid: "u1",
    ts: "2026-08-15T10:00:00Z",
    role: "assistant",
    text: MD,
    model: "claude-sonnet-5",
    sidechain: false,
    ...overrides,
  };
}

/** Every element and text node under `root`, in document order. */
function allNodes(root: Node): Node[] {
  const out: Node[] = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) out.push(walker.currentNode);
  return out;
}

describe("chat text stays selectable", () => {
  it("a re-render with the same content keeps the very same DOM nodes", () => {
    const { container, rerender } = render(<MarkdownContent content={MD} />);
    const before = allNodes(container);
    rerender(<MarkdownContent content={MD} />);
    const after = allNodes(container);
    expect(after).toHaveLength(before.length);
    after.forEach((node, i) => expect(node).toBe(before[i]));
  });

  it("the compact register (user bubble) keeps its nodes too", () => {
    const { container, rerender } = render(<MarkdownContent content={MD} compact />);
    const p = container.querySelector("p");
    rerender(<MarkdownContent content={MD} compact />);
    expect(container.querySelector("p")).toBe(p);
  });

  it("a selection inside an assistant message survives a re-render of the row", () => {
    const ev = mkEvent();
    const { container, rerender } = render(<ChatMessage ev={ev} />);
    const li = container.querySelector("li")!;
    const range = document.createRange();
    range.selectNodeContents(li);
    const sel = window.getSelection()!;
    sel.removeAllRanges();
    sel.addRange(range);
    expect(sel.toString()).toBe("item one");

    // What the chat does on a stream tick or a poll: same message, new object.
    rerender(<ChatMessage ev={{ ...ev }} />);

    expect(li.isConnected).toBe(true);
    expect(window.getSelection()!.toString()).toBe("item one");
  });

  it("a streaming append leaves the earlier blocks (and a selection in them) alone", () => {
    const { container, rerender } = render(<MarkdownContent content={"First paragraph.\n\nSecond"} />);
    const first = container.querySelector("p")!;
    rerender(<MarkdownContent content={"First paragraph.\n\nSecond paragraph grows"} />);
    expect(container.querySelector("p")).toBe(first);
  });

  it.each([
    ["assistant", mkEvent()],
    ["user", mkEvent({ role: "user", text: "Please run `npm test` and report." })],
  ])("%s text carries no select-none and no touch-callout block", (_role, ev) => {
    const { container } = render(<ChatMessage ev={ev} />);
    const text = container.querySelector("p, li, code")!;
    expect(text).not.toBeNull();
    for (let el: Element | null = text; el && el !== container; el = el.parentElement) {
      expect(el.className).not.toMatch(/select-none|touch-callout/);
      const style = (el as HTMLElement).style;
      expect(style.userSelect).not.toBe("none");
      expect(style.getPropertyValue("-webkit-user-select")).not.toBe("none");
      expect(style.getPropertyValue("-webkit-touch-callout")).not.toBe("none");
    }
  });

  it.each(["mouseDown", "touchStart", "pointerDown"] as const)(
    "%s on message text is not prevented (the browser may start a selection)",
    (kind) => {
      const { container } = render(<ChatMessage ev={mkEvent()} />);
      const code = container.querySelector("pre code")!;
      const event = createEvent[kind](code);
      fireEvent(code, event);
      expect(event.defaultPrevented).toBe(false);
    },
  );
});
