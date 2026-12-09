/**
 * The confirm dialog must not live inside its caller's DOM. A caller inside a
 * masked / clipped container (the chat list fades its bottom edge with
 * mask-image) clipped the "Delete chat?" dialog to an invisible box: the
 * operator clicked Delete and saw nothing. Rendered into document.body, no
 * ancestor style can hide it.
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ConfirmDialog, PromptDialog } from "../ConfirmDialog";

describe("ConfirmDialog renders outside its caller", () => {
  it("puts the confirm dialog under document.body, not inside the clipped parent", () => {
    render(
      <div data-testid="clipped" style={{ maskImage: "linear-gradient(black, transparent)", overflow: "hidden" }}>
        <ConfirmDialog open title="Delete chat?" onConfirm={vi.fn()} onCancel={vi.fn()} />
      </div>,
    );
    const dialog = screen.getByRole("dialog", { name: "Delete chat?" });
    expect(screen.getByTestId("clipped")).not.toContainElement(dialog);
    expect(document.body).toContainElement(dialog);
  });

  it("does the same for the prompt dialog", () => {
    render(
      <div data-testid="clipped" style={{ overflow: "hidden" }}>
        <PromptDialog open title="Rename chat" inputLabel="Name" onConfirm={vi.fn()} onCancel={vi.fn()} />
      </div>,
    );
    const dialog = screen.getByRole("dialog", { name: "Rename chat" });
    expect(screen.getByTestId("clipped")).not.toContainElement(dialog);
  });
});
