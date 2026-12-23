"use client";

/**
 * Buttons that give a permission must be the ones the person meant to press.
 * One card goes when it is answered, and the next one stands under the finger;
 * a second tap would allow what nobody has read.
 *
 * So every button of such a card is shut for a moment after the card appeared,
 * after any answer given in this chat, after what it asks for changed, and after
 * the buttons moved, whatever moved them. A press that began before they opened
 * never counts. And a yes needs the beginning and the end of what is to be
 * allowed to have been in sight.
 *
 * The place is looked at in every frame while a card is open, and once more in
 * the moment of the press itself: between two frames it can have moved too.
 */
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useScrollAnchor } from "./useScrollAnchor";

export const SHUT_MS = 1000;
/** Smaller movements are rounding. */
const MOVED = 1;
/** So much of the first and the last line has to be in sight. */
const LINE = 14;
/** In sight for less than this nobody has seen it: a card that has just come stands
 *  somewhere for a moment, until the view goes to its end. */
const SEEN_MS = 300;
/** At its end, as far as a scroller tells it. */
const NEAR = 24;

/** One chat is on the screen at a time: an answer to one card shuts all of them. */
const cards = new Set<() => void>();
/** Something in this chat was answered here just now. */
export const answeredHere = (): void => cards.forEach((shut) => shut());

/** For a question: shut for a moment after an answer to another card, whose
 *  place it may have taken. */
export function useJustAnswered(): boolean {
  const [just, setJust] = useState(false);
  useLayoutEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const shut = () => {
      clearTimeout(timer);
      setJust(true);
      timer = setTimeout(() => setJust(false), SHUT_MS);
    };
    cards.add(shut);
    return () => {
      cards.delete(shut);
      clearTimeout(timer);
    };
  }, []);
  return just;
}

/** What scrolls the card. */
function scrollerOf(el: Element): Element | null {
  for (let p = el.parentElement; p; p = p.parentElement) if (/auto|scroll/.test(getComputedStyle(p).overflowY)) return p;
  return null;
}

type Place = readonly [number, number, number, number];
const placeOf = (el: Element): Place => {
  const { left, top, width, height } = el.getBoundingClientRect();
  return [left, top, width, height];
};

export interface SteadyTap {
  /** Of the whole card. */
  card: React.RefObject<HTMLElement | null>;
  /** Of what is to be allowed: all of it. */
  wanted: React.RefObject<HTMLDivElement | null>;
  /** Of the part that holds every button. */
  buttons: React.RefObject<HTMLDivElement | null>;
  /** Every button is shut for a moment. */
  shut: boolean;
  /** Its beginning and its end were in sight. */
  read: boolean;
  /** They were not both in sight at once: worth a word. */
  long: boolean;
  /** For the part that holds the buttons. */
  watch: { onPointerDownCapture: (e: React.PointerEvent) => void; onKeyDownCapture: (e: React.KeyboardEvent) => void };
  /** Runs `then` only for a press that was meant. `yes`: it needs `read` too. */
  press: (yes: boolean, then: () => void) => (e: React.MouseEvent) => void;
}

/** `what` changes when something else is asked for. */
export function useSteadyTap(what: string | null, open: boolean): SteadyTap {
  const card = useRef<HTMLElement | null>(null);
  const wanted = useRef<HTMLDivElement | null>(null);
  const buttons = useRef<HTMLDivElement | null>(null);
  const [shut, setShut] = useState(true);
  const [read, setRead] = useState(false);
  const [long, setLong] = useState(false);
  const until = useRef(Infinity);
  const place = useRef<Place | null>(null);
  const seen = useRef({ start: false, end: false });
  /** When this was asked for here. */
  const came = useRef(0);
  /** Since when each of them is in sight without a break. */
  const since = useRef<{ start: number | null; end: number | null }>({ start: null, end: null });
  /** The press that has begun: where, and whether that button was open then. */
  const down = useRef<{ on: Element | null; open: boolean; read: boolean } | null>(null);
  const scroller = useRef<Element | null>(null);
  const anchor = useScrollAnchor();
  const move = useRef(anchor);
  useLayoutEffect(() => void (move.current = anchor));

  /** The place has moved: shut. A press that has begun on its button goes on: with
   *  it the field loses its focus, and that alone can move the view. */
  const moved = useCallback(() => {
    until.current = performance.now() + SHUT_MS;
    setShut(true);
  }, []);
  /** Something else stands there now, or somebody has just answered or come back:
   *  one that has begun already began too early for it. */
  const close = useCallback(() => {
    if (down.current) down.current.open = false;
    moved();
  }, [moved]);

  /** Where the buttons are now, and what of the text is in sight. */
  const look = useCallback(() => {
    if (!buttons.current) return;
    const at = performance.now();
    const now = placeOf(buttons.current);
    const before = place.current;
    place.current = now;
    if (before && now.some((n, i) => Math.abs(n - before[i]) > MOVED)) moved();
    if (!wanted.current || (seen.current.start && seen.current.end)) return;
    const text = wanted.current.getBoundingClientRect();
    const frame = scroller.current?.getBoundingClientRect();
    const [top, bottom] = [Math.max(frame?.top ?? 0, 0), Math.min(frame?.bottom ?? Infinity, window.innerHeight)];
    const line = Math.min(LINE, text.height);
    const stays = (which: "start" | "end", there: boolean): boolean => {
      since.current[which] = there ? (since.current[which] ?? at) : null;
      return there && at - since.current[which]! >= SEEN_MS;
    };
    const begins = text.top >= top - MOVED && text.top + line <= bottom + MOVED;
    const over = text.bottom <= bottom + MOVED && text.bottom - line >= top - MOVED;
    if (stays("start", begins)) seen.current.start = true;
    // Read from its beginning on: an end that is in sight before it is there by
    // chance, because the view stands at its own end.
    const ends = stays("end", over);
    if (seen.current.start && ends) seen.current.end = true;
    if (seen.current.start && seen.current.end) setRead(true);
    // Not while it only finds its place: a card that fits needs no word about it.
    else if (!(begins && over) && at - came.current > 2 * SEEN_MS) setLong(true);
  }, [moved]);

  // Somebody else's words, or a card that has just come.
  useLayoutEffect(() => {
    if (!open) return;
    seen.current = { start: false, end: false };
    since.current = { start: null, end: null };
    came.current = performance.now();
    place.current = null;
    setRead(false);
    setLong(false);
    close();
  }, [what, open, close]);

  useLayoutEffect(() => {
    if (!open || !card.current) return;
    scroller.current = scrollerOf(card.current);
    cards.add(close);
    let shown = false;
    /** Where the view was put for it: nobody has scrolled while it stands there. */
    let placed = NaN;
    let anew = false;
    let room = 0;
    let next = 0;
    const each = () => {
      next = requestAnimationFrame(each);
      const box = scroller.current;
      // The keyboard opened, or the phone was turned: less of it is in sight now.
      if (box && room && box.clientHeight < room && !(seen.current.start && seen.current.end)) {
        shown = false;
        seen.current.start = false;
        since.current = { start: null, end: null };
        anew = Math.abs(box.scrollTop - placed) <= MOVED;
      }
      room = box?.clientHeight ?? 0;
      // A view that stands at its end shows the buttons and not what they are for.
      // Then the first one nobody has seen yet is shown from its beginning, once,
      // however late the view got there.
      if (!shown && !seen.current.start && box && card.current && (anew || box.scrollHeight - box.clientHeight - box.scrollTop <= NEAR)) {
        // With very large letters the heading alone can fill the room: then what is
        // to be allowed stands at the top, not the words about it.
        const head = (wanted.current?.getBoundingClientRect().top ?? 0) - card.current.getBoundingClientRect().top;
        const first = head > box.clientHeight / 2 ? wanted.current! : card.current;
        const above = box.getBoundingClientRect().top - first.getBoundingClientRect().top;
        if (above > MOVED || (anew && above < -MOVED)) {
          shown = true;
          box.scrollTop -= above;
          // Held there: for the view it does not stand at its end any more.
          move.current.capture(card.current);
          move.current.restore();
          placed = box.scrollTop;
        }
        anew = false;
      }
      look();
      if (performance.now() >= until.current) setShut(false);
    };
    next = requestAnimationFrame(each);
    // Somebody comes back to the tab, or to the window: what stands there now is new
    // for them, however short they were away.
    const back = () => {
      if (document.visibilityState === "hidden") return;
      since.current = { start: null, end: null };
      close();
    };
    document.addEventListener("visibilitychange", back);
    window.addEventListener("focus", back);
    return () => {
      document.removeEventListener("visibilitychange", back);
      window.removeEventListener("focus", back);
      cards.delete(close);
      cancelAnimationFrame(next);
    };
  }, [open, close, look]);

  return useMemo(() => {
    const isOpen = () => {
      look();
      return performance.now() >= until.current;
    };
    const isRead = () => seen.current.start && seen.current.end;
    const begin = (on: Element) => {
      const open = isOpen();
      down.current = { on: on.closest("button"), open, read: isRead() };
    };
    return {
      card, wanted, buttons, shut, read, long,
      watch: {
        onPointerDownCapture: (e) => begin(e.target as Element),
        // A key held down presses again and again.
        onKeyDownCapture: (e) => {
          if (e.key !== "Enter" && e.key !== " ") return;
          if (e.repeat) e.preventDefault();
          else begin(e.target as Element);
        },
      },
      press: (yes, then) => (e) => {
        const began = down.current;
        down.current = null;
        // Nothing went down before it: a screen reader, or a voice. A finger always does.
        if (!began) {
          if (e.detail > 0 || !isOpen() || (yes && !isRead())) return;
        } else if (began.on !== e.currentTarget || !began.open || (yes && !began.read)) return;
        answeredHere();
        then();
      },
    };
  }, [shut, read, long, look]);
}
