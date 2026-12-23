"use client";

/**
 * Opening or closing something: the row that was tapped stays where it is on
 * the screen, whatever comes or goes below it. The thread owns the scrolling
 * and provides the anchor (`useFollow`); the mechanism is the old chat's.
 */
import { useCallback } from "react";
import { useAnchoredAction } from "@/components/chat/useScrollAnchor";

export function useHold(): (el: HTMLElement | null, change: () => void) => void {
  const { ref, run } = useAnchoredAction();
  return useCallback((el, change) => {
    ref.current = el;
    run(change);
  }, [ref, run]);
}
