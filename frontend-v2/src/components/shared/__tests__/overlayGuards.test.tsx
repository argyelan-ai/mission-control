import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { closeGate } from "@/components/foundation/Overlay";
import { ConfirmDialog, PromptDialog } from "../ConfirmDialog";
import { ResponsiveModal } from "../ResponsiveModal";
import ToastRenderer from "../ToastRenderer";
import { BusySheet } from "@/components/chat/PairPicker";
import { RenameChatDialog } from "@/components/layout/RenameChatDialog";
import { useNotificationStore } from "@/lib/store";

// Review findings on the window look (2026-12-25): where focus starts, the
// caller's width, closes that must be refused, and what stays above a window.

function setPhone(phone: boolean, coarse = false) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: (phone && query.includes("767")) || (coarse && query.includes("coarse")),
    media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }));
}
const settle = () => new Promise((r) => setTimeout(r, 60));
afterEach(() => vi.unstubAllGlobals());

describe("a bare window never starts on an action", () => {
  it("desktop busy window: focus on the panel, one Enter stops nothing", async () => {
    setPhone(false);
    const choose = vi.fn();
    render(<BusySheet options={["stop_and_switch", "after_turn"]} onChoose={choose} onCancel={vi.fn()} />);
    const dialog = await screen.findByRole("dialog");
    await settle();
    expect(document.activeElement).toBe(dialog);
    await userEvent.keyboard("{Enter}");
    await userEvent.keyboard(" ");
    expect(choose).not.toHaveBeenCalled();
  });

  it("a bare window with buttons only focuses its panel, not the first button", async () => {
    setPhone(false);
    render(<ResponsiveModal open onClose={vi.fn()} aria-label="m"><button>Delete everything</button></ResponsiveModal>);
    const dialog = await screen.findByRole("dialog", { name: "m" });
    await settle();
    expect(document.activeElement).toBe(dialog);
  });

  it("hand-off: the picker closes as the busy window opens; focus is in the busy window, not the picker", async () => {
    setPhone(false);
    const choose = vi.fn();
    function H() {
      const [busy, setBusy] = useState(false);
      return <>
        <ResponsiveModal open={!busy} onClose={vi.fn()} aria-label="picker"><button onClick={() => setBusy(true)}>model X</button></ResponsiveModal>
        <BusySheet options={busy ? ["stop_and_switch", "after_turn"] : null} onChoose={choose} onCancel={vi.fn()} />
      </>;
    }
    render(<H />);
    await userEvent.click(await screen.findByRole("button", { name: "model X" }));
    const sheet = await screen.findByTestId("switch-busy-sheet");
    await settle();
    expect(sheet.closest("[data-overlay-panel]")?.contains(document.activeElement)).toBe(true);
    await userEvent.keyboard("{Enter}");
    expect(choose).not.toHaveBeenCalled();
  });

  it("a window opened over another takes the focus from the one below", async () => {
    setPhone(false);
    function H() {
      const [over, setOver] = useState(false);
      return <>
        <ResponsiveModal open onClose={vi.fn()} aria-label="under"><button onClick={() => setOver(true)}>more</button></ResponsiveModal>
        <ResponsiveModal open={over} onClose={vi.fn()} aria-label="over"><button>Stop it</button></ResponsiveModal>
      </>;
    }
    render(<H />);
    await userEvent.click(await screen.findByRole("button", { name: "more" }));
    const over = await screen.findByRole("dialog", { name: "over" });
    await settle();
    expect(over.contains(document.activeElement)).toBe(true);
  });

  it("phone with a finger: a bare window does not focus its field (the keyboard stays down)", async () => {
    setPhone(true, true);
    render(<ResponsiveModal open onClose={vi.fn()} aria-label="m"><input aria-label="f" /></ResponsiveModal>);
    await screen.findByRole("dialog", { name: "m" });
    await settle();
    expect(screen.getByRole("textbox", { name: "f" })).not.toHaveFocus();
  });

  it("desktop: a bare window still gives its field the focus", async () => {
    setPhone(false);
    render(<ResponsiveModal open onClose={vi.fn()} aria-label="m"><button>x</button><input aria-label="f" /></ResponsiveModal>);
    await waitFor(() => expect(screen.getByRole("textbox", { name: "f" })).toHaveFocus());
  });
});

describe("the caller's width wins", () => {
  const panel = async () => (await screen.findByRole("dialog", { name: "m" })).className;
  it.each(["lg:max-w-[980px]", "sm:max-w-md"])("%s", async (width) => {
    setPhone(false);
    render(<ResponsiveModal open onClose={vi.fn()} aria-label="m" className={width}><p>x</p></ResponsiveModal>);
    const cls = await panel();
    expect(cls).toContain(width);
    // No fixed pixel width that would cap a wider caller.
    expect(cls).not.toMatch(/(^|\s)w-\[\d+px\]/);
  });
  it("without a width: up to 680 px", async () => {
    setPhone(false);
    render(<ResponsiveModal open onClose={vi.fn()} aria-label="m"><p>x</p></ResponsiveModal>);
    expect(await panel()).toMatch(/(^|\s)max-w-\[680px\]/);
  });
});

describe("closes that are refused", () => {
  const details = (reason: string) => {
    const cancel = vi.fn();
    return { d: { reason, cancel }, cancel };
  };
  it("a swipe or a press outside cannot close a window that is not dismissible; Esc can", () => {
    const change = vi.fn();
    for (const reason of ["swipe", "outside-press"]) {
      const { d, cancel } = details(reason);
      closeGate(change, false)(false, d);
      expect(cancel).toHaveBeenCalled();
    }
    expect(change).not.toHaveBeenCalled();
    const { d } = details("escape-key");
    closeGate(change, false)(false, d);
    expect(change).toHaveBeenCalledWith(false);
  });
  it("a dismissible window closes on a swipe", () => {
    const change = vi.fn();
    const { d, cancel } = details("swipe");
    closeGate(change, true)(false, d);
    expect(cancel).not.toHaveBeenCalled();
    expect(change).toHaveBeenCalledWith(false);
  });
  it("locked (busy) refuses every close", () => {
    const change = vi.fn();
    for (const reason of ["swipe", "outside-press", "escape-key", "close-press"]) {
      const { d, cancel } = details(reason);
      closeGate(change, true, true)(false, d);
      expect(cancel).toHaveBeenCalled();
    }
    expect(change).not.toHaveBeenCalled();
  });

  it.each([false, true])("busy confirm (phone %s): Esc, backdrop and Cancel do nothing", async (phone) => {
    setPhone(phone);
    const cancel = vi.fn(); const ok = vi.fn();
    render(<ConfirmDialog open loading title="Delete it?" onConfirm={ok} onCancel={cancel} />);
    const d = await screen.findByRole("dialog", { name: "Delete it?" });
    await settle();
    await userEvent.keyboard("{Escape}");
    await userEvent.click(screen.getByTestId("overlay-backdrop"));
    await userEvent.click(within(d).getByRole("button", { name: "Cancel" }));
    expect(cancel).not.toHaveBeenCalled();
    expect(ok).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Delete it?" })).toBeInTheDocument();
  });

  it("phone: a form window (dismissOnOutside=false) stays open on a tap outside", async () => {
    setPhone(true);
    const close = vi.fn();
    render(<ResponsiveModal open onClose={close} aria-label="m" dismissOnOutside={false}><input aria-label="f" /></ResponsiveModal>);
    await screen.findByRole("dialog", { name: "m" });
    await settle();
    await userEvent.click(screen.getByTestId("overlay-backdrop"));
    expect(close).not.toHaveBeenCalled();
  });
});

describe("prompt", () => {
  it("Enter submits trimmed; an empty field and a busy window block it", async () => {
    setPhone(false);
    const ok = vi.fn();
    const { rerender } = render(<PromptDialog open title="Name it" inputLabel="Label" defaultValue="" onConfirm={ok} onCancel={vi.fn()} />);
    const field = await screen.findByRole("textbox", { name: "Label" });
    await waitFor(() => expect(field).toHaveFocus());
    await userEvent.keyboard("{Enter}");
    expect(ok).not.toHaveBeenCalled();
    await userEvent.type(field, "  hi  {Enter}");
    expect(ok).toHaveBeenCalledWith("hi");
    rerender(<PromptDialog open loading title="Name it" inputLabel="Label" defaultValue="" onConfirm={ok} onCancel={vi.fn()} />);
    await userEvent.type(field, "{Enter}");
    expect(ok).toHaveBeenCalledTimes(1);
  });
});

describe("rename", () => {
  it("saves the trimmed text", async () => {
    setPhone(false);
    const save = vi.fn();
    render(<RenameChatDialog open value="" validate={() => null} onSave={save} onClose={vi.fn()} />);
    const field = await screen.findByRole("textbox");
    await waitFor(() => expect(field).toHaveFocus());
    await userEvent.keyboard("  New  {Enter}");
    expect(save).toHaveBeenCalledWith("New");
  });
});

describe("toasts stay above every window", () => {
  it("are layered above the overlays, readable, and a press on one does not close the window", async () => {
    setPhone(false);
    useNotificationStore.getState().clearNotifications();
    const close = vi.fn();
    render(<><ToastRenderer /><ResponsiveModal open onClose={close} aria-label="m"><p>x</p></ResponsiveModal></>);
    await screen.findByRole("dialog", { name: "m" });
    act(() => useNotificationStore.getState().addNotification({ type: "error", message: "Saved elsewhere", persistent: false }));
    const region = screen.getByText("Saved elsewhere").closest("[aria-live]") as HTMLElement;
    expect(region.className).toMatch(/z-\[110\]/);
    expect(region.closest("[aria-hidden='true']")).toBeNull();
    const dismiss = within(region).getByRole("button");
    await userEvent.click(dismiss);
    await settle();
    expect(close).not.toHaveBeenCalled();
    expect(useNotificationStore.getState().notifications[0].dismissed).toBe(true);
  });
});
