"use client";

/**
 * A draggable edge that resizes the box next to it — W3C APG "window
 * splitter": a focusable `role="separator"` that states its value and limits.
 * Mouse/pen/touch drag it; the arrow keys move it one step; Home/End jump to
 * the limits; double-click resets.
 *
 * `grows` says which way makes the box wider: "left" for a panel on the
 * right (its handle sits on its left edge), "right" for a column on the left
 * (handle on its right edge). Callers place the hit area and draw the line
 * (`className`, `lineClassName`); this component owns the behaviour.
 * Pointer capture keeps a drag alive when the pointer crosses an iframe or
 * leaves the handle.
 */
import { useRef, type KeyboardEvent, type PointerEvent } from "react";

export interface ResizeSeparatorProps {
  /** Current width in px. */
  width: number;
  min: number;
  /** May be `Infinity` while the container is not measured yet. */
  max: number;
  step: number;
  grows: "left" | "right";
  /** Accessible name (i18n). */
  label: string;
  /** Tooltip (i18n). */
  hint?: string;
  /** Live width while dragging / stepping. */
  onResize: (width: number) => void;
  /** Width to remember: on release and on every key step. */
  onCommit: (width: number) => void;
  /** Double-click: back to the default width. */
  onReset: () => void;
  /** Placement of the hit area (positioning, width, `hidden md:block` …). */
  className: string;
  /** The visible line inside the hit area. */
  lineClassName: string;
  testId?: string;
}

export function ResizeSeparator({
  width,
  min,
  max,
  step,
  grows,
  label,
  hint,
  onResize,
  onCommit,
  onReset,
  className,
  lineClassName,
  testId,
}: ResizeSeparatorProps) {
  const drag = useRef<{ startX: number; startWidth: number; last: number } | null>(null);
  const clamp = (w: number) => Math.round(Math.max(min, Math.min(w, max)));
  const sign = grows === "right" ? 1 : -1;

  function onPointerDown(e: PointerEvent<HTMLDivElement>) {
    if (e.button !== 0) return;
    e.preventDefault();
    drag.current = { startX: e.clientX, startWidth: width, last: width };
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // jsdom and old engines: the drag still works while the pointer stays on it.
    }
  }

  function onPointerMove(e: PointerEvent<HTMLDivElement>) {
    const d = drag.current;
    if (!d) return;
    const next = clamp(d.startWidth + sign * (e.clientX - d.startX));
    if (next === d.last) return;
    d.last = next;
    onResize(next);
  }

  function endDrag(e: PointerEvent<HTMLDivElement>) {
    const d = drag.current;
    if (!d) return;
    drag.current = null;
    try {
      e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      // nothing to release
    }
    if (d.last !== d.startWidth) onCommit(d.last);
  }

  function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    const wider = grows === "right" ? "ArrowRight" : "ArrowLeft";
    const narrower = grows === "right" ? "ArrowLeft" : "ArrowRight";
    let next: number | null = null;
    if (e.key === wider) next = clamp(width + step);
    else if (e.key === narrower) next = clamp(width - step);
    else if (e.key === "Home") next = min;
    else if (e.key === "End") next = clamp(max);
    if (next == null) return;
    e.preventDefault();
    onResize(next);
    onCommit(next);
  }

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      title={hint}
      aria-valuenow={Math.round(width)}
      aria-valuemin={min}
      aria-valuemax={Number.isFinite(max) ? Math.round(max) : undefined}
      tabIndex={0}
      data-testid={testId}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onKeyDown={onKeyDown}
      onDoubleClick={onReset}
      // `touch-none`: a touch drag must move the handle, not scroll the page.
      className={`group cursor-col-resize touch-none focus-visible:outline-none ${className}`}
    >
      {/* Classes only, no inline background: an inline style would beat the
          hover/focus classes (cascade note in globals.css). */}
      <span aria-hidden="true" className={`absolute transition-colors ${lineClassName}`} />
    </div>
  );
}
