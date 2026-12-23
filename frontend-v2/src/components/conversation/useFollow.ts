"use client";

/**
 * Keeps a scroller at its end while the reader is there, and leaves it alone
 * as soon as they scroll up (GES-15). Growth of any kind counts: a new entry,
 * a growing answer, the keyboard, a rotated phone.
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ScrollAnchor } from "@/components/chat/useScrollAnchor";

const NEAR = 24;

export function useFollow(firstKey: string | null) {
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
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    const grown = new ResizeObserver(() => following.current && toEnd());
    grown.observe(el);
    grown.observe(inner);
    return () => {
      el.removeEventListener("scroll", onScroll);
      grown.disconnect();
    };
  }, [toEnd]);

  // Older entries came in above: the reader keeps their line. Browsers that
  // anchor by themselves are switched off for this box (`overflow-anchor`).
  const before = useRef({ key: firstKey, height: 0 });
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    if (before.current.key !== null && before.current.key !== firstKey && !following.current) {
      el.scrollTop += el.scrollHeight - before.current.height;
      last.current = { top: el.scrollTop, height: el.scrollHeight };
    }
    before.current = { key: firstKey, height: el.scrollHeight };
  });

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
    },
  }), []);

  const isReading = useCallback(() => !following.current, []);
  return { box, content, atEnd, toEnd, isReading, anchor };
}
