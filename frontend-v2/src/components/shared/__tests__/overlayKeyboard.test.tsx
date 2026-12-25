/**
 * Windows and sheets stay above the phone keyboard (operator finding
 * 25.12.2026, installed app on an iPhone: "Rename chat" opened a centred
 * window and the keyboard covered its field and both buttons).
 *
 * Cause: iOS does not shrink the layout viewport for the keyboard. It only
 * shrinks the visual viewport (and may move it down, `offsetTop`). A layer
 * pinned with `fixed inset-0` keeps the full layout height, so a centred
 * window sits half under the keyboard and a bottom sheet wholly. Only the app
 * shell read `--keyboard-inset`; no overlay did.
 *
 * The fix: every shared full-screen layer carries `keyboard-frame` (top =
 * `--keyboard-top`, bottom = `--keyboard-inset`, phone width only), so it
 * covers exactly the visible part; the window inside is bounded by that
 * frame and scrolls in it. A sheet anchored to the bottom without a full
 * layer carries `keyboard-lift`.
 *
 * jsdom does no layout: the CSS contract is read from globals.css (as in
 * AppShell.keyboardInset.test), the classes from the rendered layers. The
 * effect is proven in real Chrome with a faked visual viewport.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { act, render, screen } from "@testing-library/react";
import { useKeyboardInset } from "@/hooks/useKeyboardInset";
import { ConfirmDialog, PromptDialog } from "../ConfirmDialog";
import { ResponsiveModal } from "../ResponsiveModal";
import { SlideOverPanel } from "../SlideOverPanel";
import { Dialog } from "@/components/foundation/Overlay";

const CSS = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../../../styles/globals.css"), "utf-8").replace(/\/\*[\s\S]*?\*\//g, "");

/** Body of the rule for `selector` inside a phone-width media block. */
function phoneRule(selector: string): string | undefined {
  const re = /@media\s*\(max-width:\s*767px\)\s*\{([\s\S]*?)\n\}/g;
  for (const m of CSS.matchAll(re)) {
    const at = m[1].indexOf(`${selector} {`);
    if (at === -1) continue;
    return m[1].slice(at, m[1].indexOf("}", at));
  }
  return undefined;
}

function setPhone(phone: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: phone && query.includes("767"), media: query, addEventListener() {}, removeEventListener() {} }));
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.documentElement.style.removeProperty("--keyboard-inset");
  document.documentElement.style.removeProperty("--keyboard-top");
});

describe("the CSS contract (phone width only)", () => {
  it("a keyboard frame covers only the visible part: top at the visual viewport, bottom above the keyboard", () => {
    const rule = phoneRule(".keyboard-frame");
    expect(rule).toBeDefined();
    expect(rule).toMatch(/top:\s*var\(--keyboard-top,\s*0px\)/);
    expect(rule).toMatch(/bottom:\s*var\(--keyboard-inset,\s*0px\)/);
  });

  it("a sheet in the frame drops the home-indicator padding while the keyboard covers it", () => {
    expect(phoneRule(".keyboard-frame .pb-safe")).toMatch(/padding-bottom:[^;]*env\(safe-area-inset-bottom\)\s*-\s*var\(--keyboard-inset,\s*0px\)/);
  });

  it("a lifted sheet stands on the keyboard and is no taller than what is left", () => {
    const rule = phoneRule(".keyboard-lift");
    expect(rule).toBeDefined();
    expect(rule).toMatch(/bottom:\s*var\(--keyboard-inset,\s*0px\)/);
    expect(rule).toMatch(/max-height:[^;]*var\(--keyboard-inset,\s*0px\)[^;]*var\(--keyboard-top,\s*0px\)/);
  });
});

describe("useKeyboardInset — the one listener", () => {
  function fakeViewport(height: number, offsetTop: number) {
    const listeners: Record<string, (() => void)[]> = {};
    const vv = {
      height,
      offsetTop,
      addEventListener: (k: string, f: () => void) => (listeners[k] ??= []).push(f),
      removeEventListener: () => {},
    };
    vi.stubGlobal("visualViewport", vv);
    vi.stubGlobal("innerHeight", 793);
    return { vv, fire: () => listeners.resize?.forEach((f) => f()) };
  }
  function Host() {
    useKeyboardInset();
    return null;
  }
  const root = () => document.documentElement.style;

  it("reports where the visible part starts once iOS moves the visual viewport down", () => {
    const { vv, fire } = fakeViewport(793, 0);
    render(<Host />);
    expect(root().getPropertyValue("--keyboard-top")).toBe("0px");
    act(() => {
      vv.height = 457;
      vv.offsetTop = 120;
      fire();
    });
    expect(root().getPropertyValue("--keyboard-inset")).toBe("216px");
    expect(root().getPropertyValue("--keyboard-top")).toBe("120px");
  });

  it("ignores a moved viewport without a keyboard (URL-bar wobble, page zoom)", () => {
    const { vv, fire } = fakeViewport(793, 0);
    render(<Host />);
    act(() => {
      vv.height = 750;
      vv.offsetTop = 30;
      fire();
    });
    expect(root().getPropertyValue("--keyboard-inset")).toBe("0px");
    expect(root().getPropertyValue("--keyboard-top")).toBe("0px");
  });
});

describe("shared windows carry the frame", () => {
  it("confirm and prompt dialog: framed layer, bounded window, the middle scrolls", async () => {
    render(<PromptDialog open title="Snooze" inputLabel="Hours" onConfirm={vi.fn()} onCancel={vi.fn()} />);
    const dialog = await screen.findByRole("dialog", { name: "Snooze" });
    expect(dialog.parentElement).toHaveClass("keyboard-frame");
    expect(dialog).toHaveClass("max-h-full");
    const field = screen.getByRole("textbox");
    expect(field.closest(".overflow-y-auto")).not.toBeNull();
    expect(field).toHaveAttribute("autocomplete", "off");
  });

  it("the confirm dialog without a field too", async () => {
    render(<ConfirmDialog open title="Delete chat?" onConfirm={vi.fn()} onCancel={vi.fn()} />);
    expect((await screen.findByRole("dialog")).parentElement).toHaveClass("keyboard-frame");
  });

  it("responsive modal: framed layer, window no taller than the frame", async () => {
    render(<ResponsiveModal open onClose={vi.fn()} aria-label="Create group"><input aria-label="Group" /></ResponsiveModal>);
    const dialog = await screen.findByRole("dialog", { name: "Create group" });
    expect(dialog.parentElement).toHaveClass("keyboard-frame");
    expect(dialog).toHaveClass("max-h-full");
  });

  it("slide-over panel: on the phone it stands on the keyboard", () => {
    render(<SlideOverPanel open onClose={vi.fn()} title="Repo"><input aria-label="Branch" /></SlideOverPanel>);
    expect(screen.getByRole("dialog", { name: "Repo" })).toHaveClass("keyboard-lift");
  });

  it.each([["desktop dialog", false], ["phone sheet", true]] as const)("foundation %s: framed viewport, window bounded by it", async (_n, phone) => {
    setPhone(phone);
    render(<Dialog title="Rename chat" open onOpenChange={() => {}}><input aria-label="Label" /></Dialog>);
    const panel = await screen.findByRole("dialog", { name: "Rename chat" });
    expect(panel.parentElement).toHaveClass("keyboard-frame");
    // Bounded by the frame (100 %), never by the full window height.
    expect(panel.className).not.toContain("100dvh");
    expect(panel.className).toMatch(/max-h-full|max-h-\[calc\(100%/);
  });
});
