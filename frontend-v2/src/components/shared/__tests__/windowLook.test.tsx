/**
 * Every shared window has the one look of the foundation overlay (operator
 * 2026-12-25: "the windows that open must fit the whole picture — now their
 * colour is much lighter and nothing is lively"). Style "Lebendig": a dark
 * warm surface in the Style A scope, a light upper edge and a soft deep
 * shadow (.ui-lift-*), no accent line on top, one title, and the red button
 * only for what destroys something.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { render, screen } from "@testing-library/react";
import { ConfirmDialog, PromptDialog } from "../ConfirmDialog";
import { ResponsiveModal } from "../ResponsiveModal";
import { ChatRowMenu } from "@/components/layout/ChatRowMenu";

function setPhone(phone: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: phone && query.includes("767"), media: query, addEventListener() {}, removeEventListener() {} }));
}
afterEach(() => vi.unstubAllGlobals());

describe.each([["desktop", false, "ui-lift-dialog"], ["phone", true, "ui-lift-sheet"]] as const)("%s", (_n, phone, lift) => {
  it("confirm dialog: the foundation window, one title, no kicker, no accent line", async () => {
    setPhone(phone);
    render(<ConfirmDialog open kicker="Are you sure" title="Delete job" body="It cannot come back." onConfirm={vi.fn()} onCancel={vi.fn()} />);
    const dialog = await screen.findByRole("dialog", { name: "Delete job" });
    expect(dialog).toHaveClass("ui-scope", "bg-ui-popover", lift);
    expect(screen.queryByText("Are you sure")).toBeNull();
    expect(Array.from(dialog.querySelectorAll("*")).some((el) => el.classList.contains("h-[2px]"))).toBe(false);
  });

  it("responsive modal: the same shell around its own content", async () => {
    setPhone(phone);
    render(
      <ResponsiveModal open onClose={vi.fn()} aria-labelledby="t">
        <h2 id="t">Import repo</h2>
      </ResponsiveModal>,
    );
    const dialog = await screen.findByRole("dialog", { name: "Import repo" });
    expect(dialog).toHaveClass("ui-scope", "bg-ui-popover", lift);
    // The content's heading names it; no second, hidden title.
    expect(screen.getAllByText("Import repo")).toHaveLength(1);
  });
});

describe("the red button only destroys", () => {
  it("danger: the destructive button; otherwise bone", async () => {
    const { rerender } = render(<ConfirmDialog open title="Delete job" confirmLabel="Delete" onConfirm={vi.fn()} onCancel={vi.fn()} />);
    expect(await screen.findByRole("button", { name: "Delete" })).toHaveClass("bg-ui-destructive");
    rerender(<ConfirmDialog open danger={false} title="Archive job" confirmLabel="Archive" onConfirm={vi.fn()} onCancel={vi.fn()} />);
    expect(await screen.findByRole("button", { name: "Archive" })).toHaveClass("bg-ui-primary");
  });

  it("prompt: Enter in the field confirms, the label names it", async () => {
    const onConfirm = vi.fn();
    render(<PromptDialog open danger={false} title="Snooze" inputLabel="Hours" defaultValue="2" onConfirm={onConfirm} onCancel={vi.fn()} />);
    const field = await screen.findByRole("textbox", { name: "Hours" });
    field.closest("form")!.requestSubmit();
    expect(onConfirm).toHaveBeenCalledWith("2");
  });
});

describe("the chat row menu", () => {
  it.each([["desktop menu", false, "chat-row-menu", "ui-lift-dialog"], ["phone sheet", true, "chat-row-sheet", "ui-lift-sheet"]] as const)("%s wears the overlay look", async (_n, sheet, testId, lift) => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    render(<ChatRowMenu open anchor={anchor} sheet={sheet} title="Release notes" kind="further" pinned={false} onAction={vi.fn()} onClose={vi.fn()} />);
    const shell = await screen.findByTestId(testId);
    const panel = sheet ? shell.lastElementChild! : shell;
    expect(panel).toHaveClass("ui-scope", "bg-ui-popover", lift);
    anchor.remove();
  });
});

describe("one focus ring per field", () => {
  // Inside the scope a bare field inside its own frame got a second, square
  // ring; the frame carries the ring instead (operator picture 2026-12-25).
  it.each(["app/repos/ImportRepoDialog.tsx", "components/loops/CreateLoopDialog.tsx"])("%s: the framed field rings its frame", (rel) => {
    const src = readFileSync(join(__dirname, "../../..", rel), "utf-8");
    expect(src).toMatch(/className="ui-focus-within /);
  });
});
