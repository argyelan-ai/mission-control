"use client";

import { useEffect, useRef, useState, type ReactNode, type TransitionEvent } from "react";

/** Duration of expanding/collapsing (design-dna: transitions 200-300 ms). Must match
 *  the CSS class `.unfold` in globals.css — the timer below is only the
 *  fallback in case `transitionend` never comes (tab in the background, element
 *  removed from layout mid-transition). */
export const UNFOLD_MS = 240;

function motionAllowed(): boolean {
  // No matchMedia (jsdom, old engines) = no motion. That keeps tests
  // deterministic, and a browser without media queries simply collapses immediately.
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  return !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** Folds content open and closed — via CSS grid `0fr → 1fr` (the only
 *  height animation that needs no measuring) plus opacity/transform on the
 *  content. When closed NOTHING is mounted (screen readers, find-in-page,
 *  tests see no hidden body). On closing, the content stays
 *  for the duration of the transition (`data-state="closing"`) and is removed after
 *  `transitionend` — at the latest after the fallback timer. */
export function Unfold({
  open,
  children,
  className,
}: {
  open: boolean;
  children: ReactNode;
  className?: string;
}) {
  // `mounted` lags behind `open` when closing; when opening it is immediately
  // true, so the content is already in the DOM for the 0fr→1fr transition.
  const [mounted, setMounted] = useState(open);
  // First frame after mount still at 0fr, so that a transition happens
  // at all (otherwise the browser jumps straight to 1fr).
  const [expanded, setExpanded] = useState(open);
  const fallback = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (fallback.current) {
      clearTimeout(fallback.current);
      fallback.current = null;
    }
    if (open) {
      setMounted(true);
      if (!motionAllowed()) {
        setExpanded(true);
        return;
      }
      const raf = requestAnimationFrame(() => setExpanded(true));
      return () => cancelAnimationFrame(raf);
    }
    setExpanded(false);
    if (!motionAllowed()) {
      setMounted(false);
      return;
    }
    fallback.current = setTimeout(() => setMounted(false), UNFOLD_MS + 80);
    return () => {
      if (fallback.current) clearTimeout(fallback.current);
    };
  }, [open]);

  if (!mounted) return null;

  const state = open ? "open" : "closing";
  const onTransitionEnd = (e: TransitionEvent<HTMLDivElement>) => {
    if (e.target !== e.currentTarget || open) return;
    setMounted(false);
  };

  return (
    <div
      data-testid="unfold"
      data-state={state}
      className={`unfold${expanded && open ? " unfold-open" : ""}${className ? ` ${className}` : ""}`}
      onTransitionEnd={onTransitionEnd}
    >
      <div className="unfold-inner">{children}</div>
    </div>
  );
}
