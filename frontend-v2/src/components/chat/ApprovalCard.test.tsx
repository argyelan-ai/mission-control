/**
 * ApprovalCard — Task B3 vitest.
 *
 * Coverage:
 *   1. renders question + one button per option
 *   2. clicking an option calls onAnswer with that option's key
 *   3. buttons disable after a click (single-shot) until a new prompt object
 *      (fresh state event) arrives, which re-enables them
 *   4. "Check in the terminal" link (catalog chat.approval.checkInTerminal) calls onShowTerminal
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { ApprovalCard } from "./ApprovalCard";
import type { ChatPrompt } from "@/lib/chatTypes";
import { C } from "@/lib/colors";

const PROMPT: ChatPrompt = {
  question: "Datei löschen erlauben?", // lang-de-ok
  options: [
    { key: "y", label: "Ja" },
    { key: "n", label: "Nein" },
  ],
};

describe("ApprovalCard", () => {
  it("renders the question and one button per option", () => {
    render(
      <ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} />,
    );
    expect(screen.getByText("Datei löschen erlauben?")).toBeInTheDocument(); // lang-de-ok
    expect(screen.getByRole("button", { name: "Ja" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Nein" })).toBeInTheDocument();
  });

  it("calls onAnswer with the clicked option's key", () => {
    const onAnswer = vi.fn();
    render(
      <ApprovalCard prompt={PROMPT} onAnswer={onAnswer} onShowTerminal={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Ja" }));
    expect(onAnswer).toHaveBeenCalledWith("y");
    expect(onAnswer).toHaveBeenCalledTimes(1);
  });

  it("after a click it collapses to one quiet line '✓ <answer> · <question>' — single-shot, no second button to press", () => {
    const onAnswer = vi.fn();
    render(
      <ApprovalCard prompt={PROMPT} onAnswer={onAnswer} onShowTerminal={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Ja" }));
    expect(screen.queryByRole("button", { name: "Ja" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Nein" })).toBeNull();
    const line = screen.getByTestId("approval-answered");
    expect(line).toHaveTextContent("Ja");
    expect(line).toHaveTextContent("Datei löschen erlauben?"); // lang-de-ok
    expect(line.style.borderLeft).toBe("");
    expect(onAnswer).toHaveBeenCalledTimes(1);
  });

  it("re-enables buttons once a new prompt (new state event) arrives", () => {
    const { rerender } = render(
      <ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Ja" }));
    expect(screen.queryByRole("button", { name: "Ja" })).toBeNull();

    const NEXT_PROMPT: ChatPrompt = {
      question: "Noch eine Datei löschen?", // lang-de-ok
      options: [
        { key: "y", label: "Ja" },
        { key: "n", label: "Nein" },
      ],
    };
    rerender(
      <ApprovalCard prompt={NEXT_PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} />,
    );
    expect(screen.getByRole("button", { name: "Ja" })).not.toBeDisabled();
  });

  it("calls onShowTerminal when the quiet link is clicked", () => {
    const onShowTerminal = vi.fn();
    render(
      <ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={onShowTerminal} />,
    );
    fireEvent.click(screen.getByText("Check in the terminal"));
    expect(onShowTerminal).toHaveBeenCalledTimes(1);
  });
});

describe("ApprovalCard — chat elements redesign (01.12.2026)", () => {
  it("a 2 px amber rule on the left, no frame and no fill; the sentence names the agent", () => {
    render(<ApprovalCard prompt={PROMPT} agentName="Alpha" onAnswer={vi.fn()} onShowTerminal={vi.fn()} />);
    const card = screen.getByTestId("approval-card");
    expect(card.style.borderLeft).toContain("2px solid");
    expect(card.style.borderLeft).toContain(C.warning);
    expect(card.style.border).not.toContain("1px");
    expect(card.style.backgroundColor).toBe("");
    expect(screen.getByTestId("approval-needs")).toHaveTextContent("Alpha needs your approval");
  });

  it("the first option is the one filled primary, the rest are quiet secondary buttons — none in amber", () => {
    render(<ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} />);
    const yes = screen.getByRole("button", { name: "Ja" });
    const no = screen.getByRole("button", { name: "Nein" });
    expect(yes).toHaveAttribute("data-rank", "primary");
    expect(no).toHaveAttribute("data-rank", "secondary");
    expect(yes.style.background).toBe(C.textPrimary);
    expect(no.getAttribute("style") ?? "").not.toContain(C.warning);
    expect(yes.getAttribute("style") ?? "").not.toContain(C.warning);
  });

  it("without a name it still says who waits, in the UI language", () => {
    render(<ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} />);
    expect(screen.getByTestId("approval-needs")).toHaveTextContent("The agent needs your approval");
  });
});

describe("ApprovalCard during a voice call (voice PR 4)", () => {
  it("scrolls into view and pulses once when the voice asks for a tap", () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const { container, rerender } = render(
      <ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} attention />,
    );
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(container.firstElementChild).toHaveAttribute("data-attention", "true");
    // A re-render with the same prompt does not scroll again.
    rerender(<ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} attention />);
    expect(scroll).toHaveBeenCalledTimes(1);
  });

  it("without a call it stays where it is", () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const { container } = render(<ApprovalCard prompt={PROMPT} onAnswer={vi.fn()} onShowTerminal={vi.fn()} />);
    expect(scroll).not.toHaveBeenCalled();
    expect(container.firstElementChild).toHaveAttribute("data-attention", "false");
  });
});
