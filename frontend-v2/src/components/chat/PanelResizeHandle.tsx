"use client";

/**
 * The drag handle on the side panel's left edge (ADR-099, operator decision
 * 01.11.2026: "the panel should be resizable in the browser").
 *
 * W3C APG "window splitter": a focusable `role="separator"` that states its
 * value and limits. Mouse/pen/touch drag it; arrow keys move it 16 px (left =
 * wider, because the panel sits on the right); Home/End jump to the limits;
 * double-click resets to the default width. The behaviour lives in the shared
 * ResizeSeparator (also used by the desktop chat column).
 *
 * The 1 px line it draws IS the panel's left border (the panel has none of
 * its own); the hit area is 8 px wide and lies inside the panel, so the
 * panel's `overflow-hidden` cannot clip it. Pointer capture keeps the drag
 * alive when the pointer crosses the browser panel's picture.
 */
import { useTranslations } from "next-intl";
import { ResizeSeparator } from "@/components/shared/ResizeSeparator";
import { PANEL_MIN, PANEL_STEP, panelMaxWidth } from "@/lib/panelWidth";

interface PanelResizeHandleProps {
  /** Current panel width in px. */
  width: number;
  /** Width of the island holding chat + panel (0 = not measured yet). */
  islandWidth: number;
  /** Live width while dragging / stepping. */
  onResize: (width: number) => void;
  /** Width to remember: on release and on every key step. */
  onCommit: (width: number) => void;
  /** Double-click: back to the default width. */
  onReset: () => void;
}

export function PanelResizeHandle({ width, islandWidth, onResize, onCommit, onReset }: PanelResizeHandleProps) {
  const t = useTranslations("sessions");
  return (
    <ResizeSeparator
      width={width}
      min={PANEL_MIN}
      max={panelMaxWidth(islandWidth)}
      step={PANEL_STEP}
      grows="left"
      label={t("panels.resize")}
      hint={t("panels.resizeHint")}
      onResize={onResize}
      onCommit={onCommit}
      onReset={onReset}
      testId="panel-resize-handle"
      className="hidden md:block absolute inset-y-0 left-0 z-10 w-2"
      // The visible line: hairline at rest, accent while hovered, dragged
      // or focused (focus needs its own sign — the global focus ring would
      // sit outside the panel and be clipped).
      lineClassName="inset-y-0 left-0 w-px bg-[var(--color-border)] group-hover:bg-[var(--color-border-accent)] group-focus-visible:bg-[var(--color-accent)] group-active:bg-[var(--color-accent)]"
    />
  );
}
