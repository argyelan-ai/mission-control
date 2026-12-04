"use client";

import { useEffect } from "react";

/**
 * Body scroll lock for modals/drawers/sheets — iOS-proof.
 *
 * `overflow: hidden` on <body> does NOT stop touch scrolling on iOS Safari
 * (the background keeps scrolling, the scroll position jumps). The only reliable
 * way is the fixed-position technique: fix the body, remember the scroll offset,
 * jump back exactly on unlock. (MOBILE-SPEC M4)
 *
 * Usage: `useBodyScrollLock(open)` in every modal/sheet component.
 * Several simultaneous locks are untangled via a counter.
 */
let lockCount = 0;
let savedScrollY = 0;

function lock() {
  if (lockCount === 0) {
    savedScrollY = window.scrollY;
    const body = document.body;
    body.style.position = "fixed";
    body.style.top = `-${savedScrollY}px`;
    body.style.left = "0";
    body.style.right = "0";
    body.style.width = "100%";
    body.style.overflow = "hidden";
  }
  lockCount++;
}

function unlock() {
  lockCount = Math.max(0, lockCount - 1);
  if (lockCount === 0) {
    const body = document.body;
    body.style.position = "";
    body.style.top = "";
    body.style.left = "";
    body.style.right = "";
    body.style.width = "";
    body.style.overflow = "";
    window.scrollTo(0, savedScrollY);
  }
}

export function useBodyScrollLock(active: boolean) {
  useEffect(() => {
    if (!active) return;
    lock();
    return unlock;
  }, [active]);
}
