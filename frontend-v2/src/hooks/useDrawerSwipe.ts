"use client";

import { useEffect, type RefObject } from "react";
import { closeVerdict, openVerdict, sheetCloseVerdict, ownsHorizontalSwipe, type Point } from "@/lib/drawerGesture";
import { useChatDrawerStore } from "@/lib/chatDrawerStore";
import { isPhoneViewport } from "@/lib/chatHistory";

function point(e: TouchEvent): Point | null {
  const t = e.touches[0] ?? e.changedTouches[0];
  return t ? { x: t.clientX, y: t.clientY } : null;
}

/**
 * Swipe from the left edge → the chat drawer, the same one the page's
 * sidebar icon opens. Only on the phone, only while the drawer is closed and
 * only where the page shows that icon (a screen with its own back link keeps
 * the swipe to the browser). Listeners are passive: scrolling is never held up.
 */
export function useEdgeSwipeToOpen(): void {
  useEffect(() => {
    let start: Point | null = null;
    const onStart = (e: TouchEvent) => {
      start = null;
      if (e.touches.length !== 1) return;
      const { open, menuButtons } = useChatDrawerStore.getState();
      if (open || menuButtons === 0 || !isPhoneViewport()) return;
      const p = point(e);
      if (!p || ownsHorizontalSwipe(e.target)) return;
      start = p;
      if (openVerdict(start, p) === "none") start = null;
    };
    const onMove = (e: TouchEvent) => {
      if (!start) return;
      const p = point(e);
      if (!p) return;
      const verdict = openVerdict(start, p);
      if (verdict === "pending") return;
      start = null;
      if (verdict === "open") useChatDrawerStore.getState().setOpen(true);
    };
    const onEnd = () => {
      start = null;
    };
    document.addEventListener("touchstart", onStart, { passive: true });
    document.addEventListener("touchmove", onMove, { passive: true });
    document.addEventListener("touchend", onEnd, { passive: true });
    document.addEventListener("touchcancel", onEnd, { passive: true });
    return () => {
      document.removeEventListener("touchstart", onStart);
      document.removeEventListener("touchmove", onMove);
      document.removeEventListener("touchend", onEnd);
      document.removeEventListener("touchcancel", onEnd);
    };
  }, []);
}

/** Swipe to the left on the open drawer (panel or scrim) → `onClose`. The
 *  chat list inside keeps its up/down scrolling. */
export function useSwipeToClose(ref: RefObject<HTMLElement | null>, active: boolean, onClose: () => void): void {
  useEffect(() => {
    const el = ref.current;
    if (!active || !el) return;
    let start: Point | null = null;
    const onStart = (e: TouchEvent) => {
      start = e.touches.length === 1 && !ownsHorizontalSwipe(e.target) ? point(e) : null;
    };
    const onMove = (e: TouchEvent) => {
      if (!start) return;
      const p = point(e);
      if (!p) return;
      const verdict = closeVerdict(start, p);
      if (verdict === "pending") return;
      start = null;
      if (verdict === "close") onClose();
    };
    const onEnd = () => {
      start = null;
    };
    el.addEventListener("touchstart", onStart, { passive: true });
    el.addEventListener("touchmove", onMove, { passive: true });
    el.addEventListener("touchend", onEnd, { passive: true });
    el.addEventListener("touchcancel", onEnd, { passive: true });
    return () => {
      el.removeEventListener("touchstart", onStart);
      el.removeEventListener("touchmove", onMove);
      el.removeEventListener("touchend", onEnd);
      el.removeEventListener("touchcancel", onEnd);
    };
  }, [ref, active, onClose]);
}

/** Swipe down on the menu sheet's head → `onClose`. */
export function useSwipeDownToClose(ref: RefObject<HTMLElement | null>, active: boolean, onClose: () => void): void {
  useEffect(() => {
    const el = ref.current;
    if (!active || !el) return;
    let start: Point | null = null;
    const onStart = (e: TouchEvent) => {
      start = e.touches.length === 1 ? point(e) : null;
    };
    const onMove = (e: TouchEvent) => {
      if (!start) return;
      const p = point(e);
      if (!p) return;
      const verdict = sheetCloseVerdict(start, p);
      if (verdict === "pending") return;
      start = null;
      if (verdict === "close") onClose();
    };
    const onEnd = () => {
      start = null;
    };
    el.addEventListener("touchstart", onStart, { passive: true });
    el.addEventListener("touchmove", onMove, { passive: true });
    el.addEventListener("touchend", onEnd, { passive: true });
    el.addEventListener("touchcancel", onEnd, { passive: true });
    return () => {
      el.removeEventListener("touchstart", onStart);
      el.removeEventListener("touchmove", onMove);
      el.removeEventListener("touchend", onEnd);
      el.removeEventListener("touchcancel", onEnd);
    };
  }, [ref, active, onClose]);
}
