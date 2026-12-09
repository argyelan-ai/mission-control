"use client";

import { useEffect } from "react";

/**
 * Virtual keyboard height as the CSS variable `--keyboard-inset` (px).
 *
 * iOS Safari does NOT support the VirtualKeyboard API (WebKit #230225,
 * open since 2021). The only reliable way: VisualViewport API -
 * difference between layout and visual viewport = keyboard height.
 * (MOBILE-SPEC M9)
 *
 * Mount once app-wide (providers.tsx). Consumers:
 *   padding-bottom: var(--keyboard-inset, 0px)
 * on fixed footers/sheets, so that buttons stay above the keyboard.
 */
export function useKeyboardInset() {
  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) return;
    const root = document.documentElement;
    const update = () => {
      const inset = Math.max(
        0,
        window.innerHeight - vv.height - vv.offsetTop
      );
      // Set only "real" keyboard heights (ignore URL-bar wobble < 80px)
      root.style.setProperty("--keyboard-inset", `${inset > 80 ? inset : 0}px`);
    };
    update();
    vv.addEventListener("resize", update);
    vv.addEventListener("scroll", update);
    return () => {
      vv.removeEventListener("resize", update);
      vv.removeEventListener("scroll", update);
      root.style.removeProperty("--keyboard-inset");
    };
  }, []);
}
