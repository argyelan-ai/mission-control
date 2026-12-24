"use client";

/**
 * Keeps a scroller at its end while the reader is there, and leaves it alone
 * as soon as they scroll up (GES-15). Growth of any kind counts: a new entry,
 * a growing answer, the keyboard, a rotated phone.
 */
import { createContext, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ScrollAnchor } from "@/hooks/useScrollAnchor";

/** Called by a part that has changed its height by itself, before it is
 *  painted: the line being read stays. */
export const Grown = createContext<() => void>(() => {});

const NEAR = 24;
const HELD = 4;
/** What a reader scrolls with, and for how long a movement is theirs after it. */
const HANDS = ["wheel", "touchmove", "keydown", "pointerdown", "pointermove", "focusin"] as const;
const UP_KEYS = new Set(["PageUp", "ArrowUp", "Home", " "]);
const HAND_MS = 500;
/** Further than the browser moves it by itself, when something around it changes. A
 *  search in the page tells of itself by nothing else. */
const FAR = 120;
/** A second tap comes within this. */
const DOUBLE_MS = 350;
/** A finger that is not up after this: its release got lost. */
const PRESS_MAX_MS = 10_000;
/** Nothing is pressed any more, although no release was told. */
const LOST = ["pointercancel", "blur", "visibilitychange", "pointermove"] as const;
/** For so long after its size changed the browser still moves things by itself. */
const RESIZE_MS = 250;

export function useFollow() {
  const box = useRef<HTMLDivElement | null>(null);
  const content = useRef<HTMLDivElement | null>(null);
  const [atEnd, setAtEnd] = useState(true);
  const following = useRef(true);
  const last = useRef({ top: 0, height: 0, room: 0 });
  /** When the reader last took hold of it: wheel, finger, key, the bar. */
  const hand = useRef(-Infinity);
  const byHand = () => performance.now() - hand.current < HAND_MS;
  /** A finger or a button is down on something in it. Nothing moves then: what is
   *  pressed must be what is let go. */
  const pressed = useRef(false);
  /** Opened by the reader at the end. They have not gone up: what comes below is
   *  followed as long as this stays in sight. */
  const opened = useRef<{ el: Element; height: number } | null>(null);

  const toEnd = useCallback(() => {
    const el = box.current;
    if (!el) return;
    following.current = true;
    opened.current = null;
    el.scrollTop = el.scrollHeight;
    last.current = { top: el.scrollTop, height: el.scrollHeight, room: el.clientHeight };
    setAtEnd(true);
  }, []);

  /** The first part in sight and those behind it, and where they stand. More
   *  than one: the topmost can be half a turn, cut by the page it came with. It
   *  is made anew when the other half arrives, and its place is lost. */
  const lines = useRef<{ el: Element; top: number }[]>([]);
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
    // Not the button for older entries: it stays at the top, whatever comes under it.
    lines.current = Array.from(parts).slice(low, low + HELD).filter((part) => part.tagName !== "BUTTON").map((part) => ({ el: part, top: part.getBoundingClientRect().top }));
  }, []);
  const keep = useCallback(() => {
    const el = box.current;
    if (!el || (following.current && !pressed.current)) return;
    const line = lines.current.find((l) => l.el.isConnected);
    if (line) {
      const moved = line.el.getBoundingClientRect().top - line.top;
      if (Math.abs(moved) > 0.5) el.scrollTop += moved;
    }
    last.current = { top: el.scrollTop, height: el.scrollHeight, room: el.clientHeight };
    note();
  }, [note]);

  useEffect(() => {
    const el = box.current;
    const inner = content.current;
    if (!el || !inner) return;
    toEnd();
    let resized = -Infinity;
    /** Something around it has just been changed. */
    let stirred = false;
    let settles = 0;
    const onScroll = () => {
      // Its own correction: what grew meanwhile still has to be evened out, so
      // the places held stay the old ones.
      const own = Math.abs(el.scrollTop - last.current.top) < 1;
      const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
      const { top, height, room } = last.current;
      const up = top - el.scrollTop;
      // Up, although nothing got shorter: that was the reader. Unless something
      // changed its size just now and nobody took hold of it: then the browser had
      // less to scroll for a moment, and moved it by itself.
      if (up > 1 && el.scrollHeight >= height && gap > NEAR / 4) {
        const still = el.scrollHeight === height && el.clientHeight === room;
        const now = performance.now();
        // The keyboard came or went, or the phone was turned: all of that room is free
        // for a moment, before the field takes its share.
        const byRoom = stirred || now - resized < RESIZE_MS || up <= el.clientHeight - room + 1;
        if (byHand() || (!byRoom && (still || up > FAR))) following.current = false;
        else if (following.current) return pressed.current ? keep() : toEnd();
      // A slow finger goes a pixel at a time: that is up as well.
      } else if (up > 0 && gap > NEAR / 4 && byHand()) following.current = false;
      else if (gap <= NEAR && !(up > 0 && byHand())) following.current = true;
      last.current = { top: el.scrollTop, height: el.scrollHeight, room: el.clientHeight };
      setAtEnd(following.current);
      if (!own) opened.current = null;
      if (!own) note();
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    const view = window.visualViewport;
    const onResize = () => void (resized = performance.now());
    window.addEventListener("resize", onResize, { capture: true });
    view?.addEventListener("resize", onResize, { capture: true });
    // The same for whatever stands around it: when that gives its room away for a
    // moment, the browser moves this by it, and all sizes are as before when the
    // scroll event comes. Nothing but the change itself tells it from a search or a
    // screen reader, which move the view without a hand as well. The event comes
    // with the next frame: after two of them nothing is left of it.
    const around = new MutationObserver((changes) => {
      if (!changes.some((c) => !el.contains(c.target))) return;
      cancelAnimationFrame(settles);
      stirred = true;
      settles = requestAnimationFrame(() => (settles = requestAnimationFrame(() => (stirred = false))));
    });
    const whole = el.closest("[data-conversation]");
    if (whole) around.observe(whole, { subtree: true, childList: true, attributeFilter: ["style", "class", "hidden", "rows"] });
    let tapped = -Infinity;
    const onHand = (e: Event) => {
      if (e.type === "pointerdown") tapped = performance.now();
      // The focus that goes up with Tab scrolls; one that comes with a tap does not.
      if (e.type === "focusin" && performance.now() - tapped < HAND_MS) return;
      // A tap on something in it, or a mouse that only passes, moves nothing.
      if (e.type === "keydown" && !UP_KEYS.has((e as KeyboardEvent).key)) return;
      if (e.type === "pointerdown" && e.target !== el) return;
      if (e.type === "pointermove" && !(e as PointerEvent).buttons) return;
      hand.current = performance.now();
    };
    for (const by of HANDS) el.addEventListener(by, onHand, { passive: true });
    let release: ReturnType<typeof setTimeout> | undefined;
    const letGo = (after = 0) => {
      clearTimeout(release);
      release = setTimeout(() => {
        pressed.current = false;
        const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
        if (gap > 1 && !byHand() && (following.current || mayFollow())) toEnd();
      }, after);
    };
    // From the window on: before anything in it looks at where it stands.
    const onDown = (e: PointerEvent) => {
      if (!(e.target instanceof Node) || !el.contains(e.target) || e.target === el) return;
      if (!pressed.current) note();
      pressed.current = true;
      clearTimeout(release);
      // A finger tells when it goes. Should that ever get lost, this ends it.
      if (e.pointerType === "touch") letGo(PRESS_MAX_MS);
    };
    // The click and a second tap belong to the press: they meet what stood there.
    const onUp = () => void (pressed.current && letGo(DOUBLE_MS));
    // Nothing is down any more, and nobody said so: a menu of the browser took it, or
    // it was let go outside the window.
    const onLost = (e: Event) => {
      if (!pressed.current) return;
      // The field loses its focus by the press itself: only the window's own counts.
      if (e.type === "blur" ? e.target !== window : e.type === "pointermove" && ((e as PointerEvent).pointerType !== "mouse" || (e as PointerEvent).buttons)) return;
      if (e.type === "pointermove") return onUp();
      letGo();
    };
    window.addEventListener("pointerdown", onDown, true);
    window.addEventListener("pointerup", onUp, true);
    for (const by of LOST) window.addEventListener(by, onLost, true);
    const mayFollow = () => {
      // Measured from the tap on: `last` knows what was just drawn already.
      if (!opened.current?.el.isConnected || el.scrollHeight <= opened.current.height) return false;
      const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
      return opened.current.el.getBoundingClientRect().top - gap >= el.getBoundingClientRect().top;
    };
    const grown = new ResizeObserver(() => (!pressed.current && (following.current || mayFollow()) ? toEnd() : keep()));
    grown.observe(el);
    grown.observe(inner);
    return () => {
      el.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onResize, { capture: true });
      view?.removeEventListener("resize", onResize, { capture: true });
      for (const by of HANDS) el.removeEventListener(by, onHand);
      clearTimeout(release);
      window.removeEventListener("pointerdown", onDown, true);
      window.removeEventListener("pointerup", onUp, true);
      for (const by of LOST) window.removeEventListener(by, onLost, true);
      grown.disconnect();
      around.disconnect();
      cancelAnimationFrame(settles);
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
    settle() {
      const el = box.current;
      if (pressed.current || !following.current) keep();
      // Not against the finger that is just going up.
      else if (el && !byHand() && el.scrollHeight - el.clientHeight - el.scrollTop > 1) toEnd();
    },
    capture(el) {
      // Opening one thing after the other is still no way up.
      opened.current = el && (following.current || opened.current) ? { el, height: Infinity } : null;
      following.current = false;
      held.current = el ? { el, top: el.getBoundingClientRect().top } : null;
    },
    restore() {
      const el = box.current;
      if (!el) return;
      if (held.current) el.scrollTop += held.current.el.getBoundingClientRect().top - held.current.top;
      held.current = null;
      last.current = { top: el.scrollTop, height: el.scrollHeight, room: el.clientHeight };
      following.current = el.scrollHeight - el.clientHeight - el.scrollTop <= 1;
      if (following.current) opened.current = null;
      else if (opened.current) opened.current.height = el.scrollHeight;
      setAtEnd(following.current);
      note();
    },
  }), [note, toEnd, keep]);

  const isReading = useCallback(() => !following.current, []);
  return { box, content, atEnd, toEnd, isReading, anchor, keep };
}
