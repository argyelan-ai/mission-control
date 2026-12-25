/**
 * The rows of the `/` and `@` lists follow the mouse only when the mouse
 * moves: a list that scrolls under a resting pointer (arrow keys) must not
 * pull the highlight along.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MentionList, MentionRow } from "../MentionList";

afterEach(cleanup);

function show(onHover: (i: number) => void) {
  render(
    <MentionList id="l" label="list" active={0} count={3}>
      {[0, 1, 2].map((i) => (
        <MentionRow key={i} id={`o${i}`} selected={i === 0} onHover={() => onHover(i)} onSelect={() => {}}>
          row {i}
        </MentionRow>
      ))}
    </MentionList>,
  );
  return screen.getAllByRole("option");
}

describe("hover in the list", () => {
  it("does not move the highlight when a row only arrives under a resting pointer", () => {
    const hover = vi.fn();
    const rows = show(hover);
    fireEvent.mouseEnter(rows[1]);
    fireEvent.mouseOver(rows[1]);
    expect(hover).not.toHaveBeenCalled();
  });

  it("moves the highlight when the pointer moves over a row", () => {
    const hover = vi.fn();
    const rows = show(hover);
    fireEvent.mouseMove(rows[1], { clientX: 40, clientY: 80 });
    expect(hover).toHaveBeenCalledWith(1);
  });

  it("ignores the mouse move the browser repeats after a scroll, at the same spot", () => {
    const hover = vi.fn();
    const rows = show(hover);
    fireEvent.mouseMove(rows[1], { clientX: 40, clientY: 80 });
    hover.mockClear();
    // The list scrolled: another row is under the same pixel.
    fireEvent.mouseMove(rows[2], { clientX: 40, clientY: 80 });
    expect(hover).not.toHaveBeenCalled();
    fireEvent.mouseMove(rows[2], { clientX: 41, clientY: 80 });
    expect(hover).toHaveBeenCalledWith(2);
  });

  it("a list that opens later has no memory of the pointer of the one before", () => {
    const first = vi.fn();
    let rows = show(first);
    fireEvent.mouseMove(rows[1], { clientX: 40, clientY: 80 });
    cleanup();
    const second = vi.fn();
    rows = show(second);
    // The same pixel, but another list: the move counts.
    fireEvent.mouseMove(rows[1], { clientX: 40, clientY: 80 });
    expect(second).toHaveBeenCalledWith(1);
  });
});
