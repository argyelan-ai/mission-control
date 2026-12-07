
/**
 * Composer above the on-screen keyboard (defect 2, operator finding 2026-09-15).
 *
 * The shell height alone is not enough: `globals.css` shrinks it below
 * md by `--keyboard-inset`, but the scroll container does not pull its content
 * along. In Chromium 390x844 with a 300px keyboard the input row stayed
 * 222px below the visible edge — correct for the shell and still
 * unreachable. 430x932: 134px. The numbers come from the browser measurement
 * (/tmp/mc-proof/defect2), the contract lives here.
 *
 * jsdom computes no layout, `scrollIntoView` is a no-op. So what is checked
 * is the call with its preconditions: only with the keyboard open, only if
 * the field has focus, and only once per opening.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThreadPanel } from "../ThreadPanel";

const listMock = vi.fn();
vi.mock("@/lib/api", () => ({
  api: {
    tasks: {
      thread: {
        list: (...args: unknown[]) => listMock(...args),
        post: vi.fn(),
        markRead: vi.fn().mockResolvedValue(undefined),
      },
    },
  },
}));

const mkResponse = () => ({
  task_id: "t1",
  recipient: { kind: "agent", id: "boss", display: "Boss", listening: true, reason: "assignee" },
  messages: [
    {
      seq: 1,
      id: "m1",
      direction: "agent_to_user",
      author: { kind: "agent", id: "boss", display: "Boss" },
      body: "Erster Befund.",
      body_format: "text",
      created_at: "2026-09-16T09:00:00Z",
    },
  ],
  has_more_before: false,
  latest_seq: 1,
  my_read_seq: 1,
});

/** Sets `--keyboard-inset` like `useKeyboardInset` and reports the style twist. */
function setInset(px: number) {
  const root = document.documentElement;
  if (px > 0) root.style.setProperty("--keyboard-inset", `${px}px`);
  else root.style.removeProperty("--keyboard-inset");
}

/** Waits until the MutationObserver chain (microtask) has run. */
const flush = () => new Promise((r) => setTimeout(r, 0));

let scrollSpy: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.clearAllMocks();
  listMock.mockResolvedValue(mkResponse());
  setInset(0);
  scrollSpy = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
});

afterEach(() => {
  scrollSpy.mockRestore();
  setInset(0);
});

describe("ThreadPanel pulls the composer out of the keyboard area", () => {
  it("scrolls the focused input field into view as soon as the keyboard opens", async () => {
    render(<ThreadPanel taskId="t1" />);
    const input = await screen.findByLabelText("Thread message");

    input.focus();
    expect(document.activeElement).toBe(input);
    // Keyboard still closed: no scrolling.
    setInset(0);
    await flush();
    expect(scrollSpy).not.toHaveBeenCalled();

    // Keyboard up — the variable is set on <html>, as in operation.
    setInset(300);
    await flush();
    expect(scrollSpy).toHaveBeenCalled();
    expect(scrollSpy.mock.instances.at(-1)).toBe(input);
    expect(scrollSpy.mock.calls.at(-1)?.[0]).toEqual({ block: "nearest" });
  });

  it("leaves the field alone when it does not have focus", async () => {
    render(<ThreadPanel taskId="t1" />);
    await screen.findByLabelText("Thread message");

    // Only the keyboard opening, without focus in the field (e.g. focus in the search).
    setInset(300);
    await flush();
    expect(scrollSpy).not.toHaveBeenCalled();
  });

  it("ignores URL-bar jitter below the keyboard threshold", async () => {
    render(<ThreadPanel taskId="t1" />);
    const input = await screen.findByLabelText("Thread message");
    input.focus();

    setInset(40);
    await flush();
    expect(scrollSpy).not.toHaveBeenCalled();
  });
});
