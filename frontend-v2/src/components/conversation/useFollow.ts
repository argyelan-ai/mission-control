"use client";

/**
 * Keeps a scroller at its end while the reader is there, and leaves it alone
 * as soon as they scroll up (GES-15). Growth of any kind counts: a new entry,
 * a growing answer, the keyboard, a rotated phone.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ScrollAnchor } from "@/components/chat/useScrollAnchor";

const NEAR = 24;

export function useFollow() {
  const box = useRef<HTMLDivElement | null>(null);
  const content = useRef<HTMLDivElement | null>(null);
  const [atEnd, setAtEnd] = useState(true);
  const following = useRef(true);
  const last = useRef({ top: 0, height: 0 });

  const toEnd = useCallback(() => {
    const el = box.current;
    if (!el) return;
    following.current = true;
    el.scrollTop = el.scrollHeight;
    last.current = { top: el.scrollTop, height: el.scrollHeight };
    setAtEnd(true);
  }, []);

  /** The first part in sight, and where it stands. */
  const line = useRef<{ el: Element; top: number } | null>(null);
  const note = useCallback(() => {
    const el = box.current;
    const parts = content.current?.children;
    if (!el || !parts) return;
    const edge = el.getBoundingClientRect().top;
    let [low, high] = [0, parts.length - 1];
    while (low < high) {
      const mid = (low + high) >> 1;
      if (parts[mid].getBoundingClientRect().bottom > edge) high = mid;
      else low = mid + 1;
    }
    const part = parts[low];
    line.current = part ? { el: part, top: part.getBoundingClientRect().top } : null;
  }, []);
  const keep = useCallback(() => {
    const el = box.current;
    if (!el || following.current) return;
    if (line.current?.el.isConnected) {
      const moved = line.current.el.getBoundingClientRect().top - line.current.top;
      if (Math.abs(moved) > 0.5) el.scrollTop += moved;
    }
    last.current = { top: el.scrollTop, height: el.scrollHeight };
    note();
  }, [note]);

  useEffect(() => {
    const el = box.current;
    const inner = content.current;
    if (!el || !inner) return;
    toEnd();
    const onScroll = () => {
      const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
      // Up, although nothing got shorter: that was the reader.
      if (el.scrollTop < last.current.top - 1 && el.scrollHeight >= last.current.height && gap > NEAR / 4) following.current = false;
      else if (gap <= NEAR) following.current = true;
      last.current = { top: el.scrollTop, height: el.scrollHeight };
      setAtEnd(following.current);
      note();
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    const grown = new ResizeObserver(() => (following.current ? toEnd() : keep()));
    grown.observe(el);
    grown.observe(inner);
    return () => {
      el.removeEventListener("scroll", onScroll);
      grown.disconnect();
    };
  }, [toEnd, keep, note]);

  // Whoever reads further up keeps their line, whatever comes or goes above
  // it: older entries, a picture, the button that led there. Browsers that
  // anchor by themselves are switched off for this box (`overflow-anchor`).
  useLayoutEffect(keep);

  // Something is opened or closed: the tapped row, not the end, is what the
  // reader looks at now.
  const held = useRef<{ el: Element; top: number } | null>(null);
  const anchor = useMemo<ScrollAnchor>(() => ({
    capture(el) {
      following.current = false;
      held.current = el ? { el, top: el.getBoundingClientRect().top } : null;
    },
    restore() {
      const el = box.current;
      if (!el) return;
      if (held.current) el.scrollTop += held.current.el.getBoundingClientRect().top - held.current.top;
      held.current = null;
      last.current = { top: el.scrollTop, height: el.scrollHeight };
      following.current = el.scrollHeight - el.clientHeight - el.scrollTop <= 1;
      setAtEnd(following.current);
      note();
    },
  }), [note]);

  const isReading = useCallback(() => !following.current, []);
  return { box, content, atEnd, toEnd, isReading, anchor };
}
