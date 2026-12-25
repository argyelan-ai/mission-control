/**
 * The phone's swipe gestures for the chat drawer (components/layout/ChatDrawer.tsx).
 *
 * One drawer, one way in: a swipe from the left edge opens the same drawer as
 * the page's sidebar icon (DrawerButton) — and only on a page that shows such
 * an icon; a swipe to the left on the open drawer closes it. The browser's own
 * edge swipe (history back) lands on the same drawer too: see
 * `useChatDrawer.openForBack` and the sessions page.
 *
 * Pure decisions, no React — the hooks feed them touch points.
 */

export type Point = { x: number; y: number };

/** A swipe that opens the drawer must start this close to the left edge.
 *  Safari's own back swipe starts in the same strip; where the browser takes
 *  the touch (touchcancel), its history back opens the same drawer. In an
 *  app on the home screen nothing takes it, so this gesture is the way. */
export const EDGE_ZONE_PX = 32;

/** Distance a finger has to travel sideways before the swipe counts. */
export const SWIPE_DISTANCE_PX = 56;

/** Sideways must clearly win over up/down: |dy| at most this share of |dx|.
 *  A scroll through the chat that drifts a little to the right stays a scroll. */
export const SWIPE_SLOPE = 0.6;

/** Movement up or down before the swipe is decided makes it a scroll. */
export const SCROLL_LOCK_PX = 12;

export type SwipeVerdict = "open" | "close" | "pending" | "none";

function horizontal(start: Point, now: Point): { dx: number; dy: number } {
  return { dx: now.x - start.x, dy: Math.abs(now.y - start.y) };
}

/** Swipe to the right from the left edge, drawer closed. */
export function openVerdict(start: Point, now: Point): SwipeVerdict {
  if (start.x > EDGE_ZONE_PX) return "none";
  const { dx, dy } = horizontal(start, now);
  if (dx >= SWIPE_DISTANCE_PX) return dy <= dx * SWIPE_SLOPE ? "open" : "none";
  if (dy > SCROLL_LOCK_PX && dy > Math.max(dx, 0)) return "none";
  return "pending";
}

/** Swipe to the left anywhere on the open drawer. */
export function closeVerdict(start: Point, now: Point): SwipeVerdict {
  const { dx, dy } = horizontal(start, now);
  if (-dx >= SWIPE_DISTANCE_PX) return dy <= -dx * SWIPE_SLOPE ? "close" : "none";
  if (dy > SCROLL_LOCK_PX && dy > Math.max(-dx, 0)) return "none";
  return "pending";
}

/** Where a sideways swipe belongs to the content, not to the drawer: a text
 *  field (moving the caret, selecting), something marked
 *  `data-no-drawer-swipe`, or anything that scrolls sideways (code blocks,
 *  tables, a row of chips). */
export function ownsHorizontalSwipe(target: EventTarget | null): boolean {
  let el = target instanceof Element ? target : null;
  while (el && el !== document.body) {
    if (el.closest("input, textarea, select, [contenteditable=''], [contenteditable='true'], [data-no-drawer-swipe]")) return true;
    if (el instanceof HTMLElement && el.scrollWidth > el.clientWidth) {
      const overflowX = getComputedStyle(el).overflowX;
      if (overflowX === "auto" || overflowX === "scroll") return true;
    }
    el = el.parentElement;
  }
  return false;
}

/** A swipe down on the menu sheet's head closes it (the bottom sheet's
 *  close, as the left swipe closed the side drawer). */
export function sheetCloseVerdict(start: Point, now: Point): SwipeVerdict {
  const dy = now.y - start.y;
  const dx = Math.abs(now.x - start.x);
  if (dy >= SWIPE_DISTANCE_PX) return dx <= dy * SWIPE_SLOPE ? "close" : "none";
  if (dx > SCROLL_LOCK_PX && dx > Math.max(dy, 0)) return "none";
  return "pending";
}
