/**
 * Width of the desktop chat column (the shell's left sidebar, ChatSidebar).
 *
 * The column was a fixed 256 px (`w-64`). It now has a drag handle on its
 * right edge, like a desktop chat app; these are its limits and its memory —
 * the same shape as the side panel's (lib/panelWidth.ts). Widths are CSS
 * pixels; the cap also depends on the viewport so the page beside the column
 * never gets squeezed.
 */

/** Below this the wordmark + voice button and the "Search ⌘K" row break. */
export const SIDEBAR_MIN = 224;
/** Wider than this is just empty row space. */
export const SIDEBAR_MAX = 400;
/** First width and the double-click reset — the template column (24.12.2026). */
export const SIDEBAR_DEFAULT = 300;
/** One arrow-key step (same as the side panel). */
export const SIDEBAR_STEP = 16;
/** The page beside the column keeps at least this much of the viewport. */
export const SIDEBAR_MAIN_MIN = 480;

/** One width per browser. */
export const SIDEBAR_WIDTH_STORAGE_KEY = "mc.sidebar.width";

/** Largest allowed width for this viewport width (0 = not measured yet). */
export function sidebarMaxWidth(viewportWidth: number): number {
  if (viewportWidth <= 0) return SIDEBAR_MAX;
  return Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, viewportWidth - SIDEBAR_MAIN_MIN));
}

/** Keeps a wanted width inside the limits; a width remembered on a wide
 *  screen is capped the same way on a smaller one. */
export function clampSidebarWidth(width: number, viewportWidth: number): number {
  return Math.round(Math.max(SIDEBAR_MIN, Math.min(width, sidebarMaxWidth(viewportWidth))));
}

/** The remembered width, or `null` when none (or garbage) is stored. */
export function loadSidebarWidth(): number | null {
  try {
    const raw = localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY);
    if (raw == null || raw.trim() === "") return null;
    const n = Number(raw);
    return Number.isFinite(n) && n > 0 ? n : null;
  } catch {
    return null;
  }
}

/** `null` forgets the width (double-click reset). */
export function saveSidebarWidth(width: number | null): void {
  try {
    if (width == null) localStorage.removeItem(SIDEBAR_WIDTH_STORAGE_KEY);
    else localStorage.setItem(SIDEBAR_WIDTH_STORAGE_KEY, String(Math.round(width)));
  } catch {
    // Blocked storage (private mode): the width simply is not remembered.
  }
}
