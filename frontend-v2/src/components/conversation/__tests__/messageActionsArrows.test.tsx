/** Arrow keys walk from one action row to the next one that has a button: a
 *  row with only a time (nothing to copy or quote) is passed, not a dead end. */
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { MessageActions } from "../MessageActions";

afterEach(cleanup);

const rows = () => [...document.querySelectorAll<HTMLElement>("[data-testid='message-actions']")];

function show() {
  render(
    <div role="log">
      <MessageActions text="old" at="2026-12-24T08:00:00Z" side="left" shown />
      <MessageActions text="preview" at="2026-12-24T08:01:00Z" side="left" shown copy={false} />
      <MessageActions text="new" at="2026-12-24T08:02:00Z" side="left" shown />
    </div>,
  );
}

describe("arrow keys between action rows", () => {
  it("go past a row that has no button, in both directions", () => {
    show();
    const [oldest, , newest] = rows();
    const last = newest.querySelector("button")!;
    last.focus();
    fireEvent.keyDown(last, { key: "ArrowUp" });
    expect(oldest.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
    expect(newest.contains(document.activeElement)).toBe(true);
  });

  it("stay where they are at the ends, and keep the page from scrolling only when they move", () => {
    show();
    const first = rows()[0].querySelector("button")!;
    first.focus();
    const stayed = fireEvent.keyDown(first, { key: "ArrowUp" });
    expect(stayed).toBe(true); // not prevented: nothing moved
    expect(document.activeElement).toBe(first);
  });
});
