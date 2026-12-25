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
/** Under the buttons of a card that comes up to be answered: not flush with the edge. */
const AIR = 12;
/** So long after it was sent a message can still be drawn anew. */
const SENT_MS = 10_000;
/** A second tap comes within this. */
const DOUBLE_MS = 350;
/** A finger that is not up after this: its release got lost. */
const PRESS_MAX_MS = 10_000;
/** Nothing is pressed any more, although no release was told. */
const LOST = ["pointercancel", "blur", "visibilitychange", "pointermove"] as const;
/** For so long after its size changed the browser still moves things by itself. */
const RESIZE_MS = 250;
/** For so long after a jump to the end a view that still glides is not the reader. */
const GLIDE_MS = 600;

/** The browser rounds what it scrolls. Measured anew every time, a place would creep
 *  by that little with every line that is written. */
const sameTop = (before: number | undefined, now: number): number => (before !== undefined && Math.abs(before - now) < 1 ? before : now);

/** Of something that shrinks a little while it is pressed the middle stays. */
const middleOf = (el: Element): number => {
  const { top, bottom } = el.getBoundingClientRect();
  return (top + bottom) / 2;
};

/** `asks`: a card in it waits for an answer. Only then is it looked for: a long chat
 *  has tens of thousands of elements, and this runs with every scroll. */
export function useFollow(asks: boolean) {
  const box = useRef<HTMLDivElement | null>(null);
  const content = useRef<HTMLDivElement | null>(null);
  const [atEnd, setAtEnd] = useState(true);
  const following = useRef(true);
  const last = useRef({ top: 0, height: 0, room: 0 });
  /** When the reader last took hold of it: wheel, finger, key, the bar. */
  const hand = useRef(-Infinity);
  const byHand = () => performance.now() - hand.current < HAND_MS;
  /** Fingers or a button that are down on something in it, and where that stands.
   *  It does not move then: what is pressed must be what is let go. */
  const pressed = useRef<{ by: Set<number>; el: Element; at: number } | null>(null);
  /** The hand goes up, and is not far enough yet to have left the end. */
  const rising = useRef(false);
  const isHeld = () => !!pressed.current || (rising.current && byHand());
  /** Opened by the reader at the end. They have not gone up: what comes below is
   *  followed as long as this stays in sight. */
  const opened = useRef<{ el: Element; height: number } | null>(null);

  /** Cards that wait for an answer and are in sight, and where they stand. The
   *  first of them stays there, whatever is written around it: buttons that wander
   *  can be answered by nobody, and are shut for a moment by every step they take. */
  const waits = useRef<{ card: Element; part: Element; top: number }[]>([]);
  const asking = useRef(asks);
  useLayoutEffect(() => void (asking.current = asks));
  const noteCard = useCallback(() => {
    const el = box.current;
    if (!el) return;
    if (!asking.current) return void (waits.current = []);
    const frame = el.getBoundingClientRect();
    const before = waits.current;
    waits.current = [...el.querySelectorAll("[data-waits]")].flatMap((card) => {
      // Its buttons, or the part of it that is being read.
      for (const part of [card.querySelector("[data-buttons]"), card]) {
        const at = part?.getBoundingClientRect();
        if (part && at && at.top < frame.bottom && at.bottom > frame.top) return [{ card, part, top: sameTop(before.find((w) => w.part === part)?.top, at.top) }];
      }
      return [];
    });
  }, []);
  /** The first that still waits. When the one before it has been answered it takes
   *  over, wherever it is, and comes as far into sight as its buttons need: it is
   *  not left behind. */
  const waiting = () => {
    const el = box.current;
    if (!el || !waits.current.length) return undefined;
    const stays = (w: { card: Element; part: Element }) => w.card.isConnected && w.card.hasAttribute("data-waits") && w.part.isConnected;
    const [first] = waits.current;
    if (stays(first)) return first;
    const card = waits.current.find(stays)?.card ?? el.querySelector("[data-waits]");
    if (!card) return undefined;
    const part = card.querySelector("[data-buttons]") ?? card;
    const [at, frame] = [part.getBoundingClientRect(), el.getBoundingClientRect()];
    const stood = waits.current.find((w) => w.part === part)?.top ?? at.top;
    return { card, part, top: Math.max(frame.top, Math.min(stood, frame.top + el.clientHeight - at.height - AIR)) };
  };

  const toEnd = useCallback(() => {
    const el = box.current;
    if (!el) return;
    following.current = true;
    rising.current = false;
    opened.current = null;
    el.scrollTop = el.scrollHeight;
    last.current = { top: el.scrollTop, height: el.scrollHeight, room: el.clientHeight };
    setAtEnd(true);
    noteCard();
  }, [noteCard]);

  /** Until when a jump holds the end, and the frame that gives the scroller back. */
  const jump = useRef({ until: -Infinity, frame: 0 });
  /** To the end because the reader asked for it, also out of a view that still glides
   *  after a flick. iOS goes on with the glide and writes its own place over the new
   *  one, frame by frame; only a box that cannot scroll makes it stop. So it cannot,
   *  for two frames. The flick before the tap is no way up any more either. */
  const jumpToEnd = useCallback(() => {
    const el = box.current;
    if (!el) return;
    cancelAnimationFrame(jump.current.frame);
    hand.current = -Infinity;
    jump.current.until = performance.now() + GLIDE_MS;
    el.style.overflowY = "hidden";
    // The browser has to see it before the place is set.
    void el.offsetHeight;
    toEnd();
    jump.current.frame = requestAnimationFrame(() => {
      jump.current.frame = requestAnimationFrame(() => {
        el.style.overflowY = "";
        if (performance.now() < jump.current.until) toEnd();
      });
    });
  }, [toEnd]);
  /** The reader has it again, at once: also in the two frames in which it cannot scroll. */
  const endJump = useCallback(() => {
    cancelAnimationFrame(jump.current.frame);
    jump.current.until = -Infinity;
    if (box.current) box.current.style.overflowY = "";
  }, []);
  useEffect(() => () => cancelAnimationFrame(jump.current.frame), []);

  /** The person's own message that has just been sent. */
  const mine = useRef<{ id: string; el: Element; until: number } | null>(null);
  /** Who sends something sees it: to the end, once, and then a card holds again. */
  const sent = useCallback(() => {
    jumpToEnd();
    const own = [...(content.current?.querySelectorAll("article[data-message]") ?? [])].at(-1);
    mine.current = own ? { id: own.getAttribute("data-message")!, el: own, until: performance.now() + SENT_MS } : null;
  }, [jumpToEnd]);
  /** Its bubble is drawn anew when the server has it. It is away for a moment then,
   *  and the view does not reach that far any more. */
  const isDrawnAnew = () => {
    const own = mine.current;
    if (!own || own.el.isConnected) return false;
    if (performance.now() > own.until) return !!(mine.current = null);
    const el = [...(content.current?.querySelectorAll("article[data-message]") ?? [])].find((e) => e.getAttribute("data-message") === own.id);
    if (el) own.el = el;
    return !!el;
  };

  /** What is new is followed, but for a card that waits. */
  const follow = useCallback(() => {
    const el = box.current;
    if (!el) return;
    if (isDrawnAnew()) return toEnd();
    const held = waiting();
    if (!held) return toEnd();
    // What moves from here on is the card being held, not a glide.
    jump.current.until = -Infinity;
    const { part, top } = held;
    const at = part.getBoundingClientRect();
    // The keyboard came, or the button below: as far up as the buttons need.
    const over = Math.min(at.height + AIR, el.clientHeight) + top - el.getBoundingClientRect().top - el.clientHeight;
    const to = part === held.card || over <= 0 ? top : top - over;
    if (Math.abs(at.top - to) > 0.5) el.scrollTop += at.top - to;
    last.current = { top: el.scrollTop, height: el.scrollHeight, room: el.clientHeight };
    setAtEnd(el.scrollHeight - el.clientHeight - el.scrollTop <= NEAR);
    noteCard();
  }, [toEnd, noteCard]);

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
    noteCard();
    const before = lines.current;
    const held: typeof lines.current = [];
    for (let i = low; i < Math.min(low + HELD, parts.length); i++) {
      const part = parts[i];
      if (part.tagName !== "BUTTON") held.push({ el: part, top: sameTop(before.find((l) => l.el === part)?.top, part.getBoundingClientRect().top) });
    }
    lines.current = held;
  }, [noteCard]);
  const keep = useCallback(() => {
    const el = box.current;
    if (!el || (following.current && !isHeld())) return;
    // What is pressed first: something can come above it in the same part.
    const down = pressed.current && pressed.current.el !== el && pressed.current.el.isConnected ? pressed.current : null;
    const card = waiting();
    const line = lines.current.find((l) => l.el.isConnected);
    if (down || card || line) {
      const moved = down ? middleOf(down.el) - down.at : card ? card.part.getBoundingClientRect().top - card.top : line!.el.getBoundingClientRect().top - line!.top;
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
    /** No neighbour can give away more room than it has. */
    const whole = el.closest("[data-conversation]");
    const onScroll = () => {
      // What is left of a glide, just after a jump to the end.
      if (performance.now() < jump.current.until && el.scrollHeight - el.clientHeight - el.scrollTop > 1) return toEnd();
      // Its own correction: what grew meanwhile still has to be evened out, so
      // the places held stay the old ones.
      const own = Math.abs(el.scrollTop - last.current.top) < 1;
      const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
      const { top, height, room } = last.current;
      const up = top - el.scrollTop;
      // Down again, or back at the end.
      if (up < 0 || gap <= 1) rising.current = false;
      // Up, although nothing got shorter: that was the reader. Unless something
      // changed its size just now and nobody took hold of it: then the browser had
      // less to scroll for a moment, and moved it by itself.
      if (up > 1 && el.scrollHeight >= height && gap > NEAR / 4) {
        const still = el.scrollHeight === height && el.clientHeight === room;
        const now = performance.now();
        // The keyboard came or went, or the phone was turned: all of that room is free
        // for a moment, before the field takes its share.
        const byRoom = (stirred && up <= (whole?.clientHeight ?? 0) - el.clientHeight + 1) || now - resized < RESIZE_MS || up <= el.clientHeight - room + 1;
        if (byHand() || (!byRoom && (still || up > FAR))) following.current = false;
        else if (following.current) return isHeld() ? keep() : follow();
      // A slow finger goes a pixel at a time: that is up as well.
      } else if (up > 0 && gap > NEAR / 4 && byHand()) following.current = false;
      else if (up > 0 && gap > 1 && byHand() && following.current) {
        rising.current = true;
        if (!pressed.current) letGo(HAND_MS);
      }
      else if (gap <= NEAR && !(up > 0 && byHand())) following.current = true;
      last.current = { top: el.scrollTop, height: el.scrollHeight, room: el.clientHeight };
      setAtEnd(following.current && (gap <= NEAR || !waiting()));
      if (own) return;
      opened.current = null;
      note();
      if (pressed.current) pressed.current.at = middleOf(pressed.current.el);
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
    if (whole) around.observe(whole, { subtree: true, childList: true, attributeFilter: ["style", "class", "hidden", "rows"] });
    let tapped = -Infinity;
    const onHand = (e: Event) => {
      if (e.type === "pointerdown") tapped = performance.now();
      // The focus that goes up with Tab scrolls; one that comes with a tap does not.
      if (e.type === "focusin" && performance.now() - tapped < HAND_MS) return;
      // A tap on something in it, or a mouse that only passes, moves nothing.
      if (e.type === "keydown" && !UP_KEYS.has((e as KeyboardEvent).key)) return;
      if (e.type === "pointerdown" && !onBar(e as PointerEvent)) return;
      if (e.type === "pointermove" && !(e as PointerEvent).buttons) return;
      hand.current = performance.now();
      endJump();
    };
    for (const by of HANDS) el.addEventListener(by, onHand, { passive: true });
    /** The bar at the side: who holds that moves the view, and wants to. */
    const onBar = (e: PointerEvent) => e.target === el && e.clientX >= el.getBoundingClientRect().left + el.clientLeft + el.clientWidth;
    let release: ReturnType<typeof setTimeout> | undefined;
    const letGo = (after = 0) => {
      clearTimeout(release);
      release = setTimeout(() => {
        pressed.current = null;
        const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
        if (gap <= 1 || !(following.current || mayFollow())) return;
        // The hand has moved a little just now and gone nowhere: a moment later.
        if (byHand()) letGo(hand.current + HAND_MS - performance.now() + 1);
        else follow();
      }, after);
    };
    // From the window on: before anything in it looks at where it stands.
    const onDown = (e: PointerEvent) => {
      if (!(e.target instanceof Element) || !el.contains(e.target)) return;
      endJump();
      if (onBar(e)) return;
      if (!pressed.current?.by.size) {
        note();
        pressed.current = { by: new Set(), el: e.target, at: middleOf(e.target) };
      }
      pressed.current.by.add(e.pointerId);
      clearTimeout(release);
      // A finger tells when it goes. Should that ever get lost, this ends it.
      if (e.pointerType === "touch") letGo(PRESS_MAX_MS);
    };
    /** One of them is up; the others hold on. */
    const lift = (e: PointerEvent, after: number) => {
      const by = pressed.current?.by;
      if (by?.delete(e.pointerId) && !by.size) letGo(after);
    };
    // The click and a second tap belong to the press: they meet what stood there.
    const onUp = (e: PointerEvent) => lift(e, DOUBLE_MS);
    // Nothing is down any more, and nobody said so: a menu of the browser took it, or
    // it was let go outside the window.
    const onLost = (e: Event) => {
      if (e.type === "pointercancel") lift(e as PointerEvent, 0);
      else if (e.type === "pointermove") {
        if ((e as PointerEvent).pointerType === "mouse" && !(e as PointerEvent).buttons) lift(e as PointerEvent, DOUBLE_MS);
      // The field loses its focus by the press itself: only the window's own counts.
      } else if (pressed.current && (e.type !== "blur" || e.target === window)) letGo();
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
    const grown = new ResizeObserver(() => (!isHeld() && (following.current || mayFollow()) ? follow() : keep()));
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
  }, [toEnd, follow, keep, note, endJump]);

  // Whoever reads further up keeps their line, whatever comes or goes above
  // it: older entries, a picture, the button that led there. Browsers that
  // anchor by themselves are switched off for this box (`overflow-anchor`).
  useLayoutEffect(keep);
  // At once, not with the next growth, which can be long after.
  useLayoutEffect(() => {
    if (following.current && !pressed.current && isDrawnAnew()) toEnd();
  });

  // Something is opened or closed: the tapped row, not the end, is what the
  // reader looks at now.
  const held = useRef<{ el: Element; top: number } | null>(null);
  const anchor = useMemo<ScrollAnchor>(() => ({
    settle() {
      const el = box.current;
      if (isHeld() || !following.current) keep();
      // Not against the finger that is just going up.
      else if (el && !byHand() && el.scrollHeight - el.clientHeight - el.scrollTop > 1) follow();
    },
    capture(el) {
      endJump();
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
  }), [note, follow, keep, endJump]);

  const isReading = useCallback(() => !following.current, []);
  return { box, content, atEnd, jumpToEnd, sent, isReading, anchor, keep };
}
