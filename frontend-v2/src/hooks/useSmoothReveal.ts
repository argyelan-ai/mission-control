"use client";

import { useEffect, useRef, useState } from "react";

/**
 * Smooth reveal of a text that arrives in snapshots.
 *
 * The ACP bridge sends the whole answer-so-far about every 0.1 s (omp-bridge
 * `PREVIEW_INTERVAL_S`, read by a tailer ticking every 0.1 s — so a snapshot
 * lands every 0.1–0.2 s). Shown as-is, the answer moves in small jerks. This hook lets the new part run in word by word, at a rate that
 * finishes the backlog about when the next snapshot is due — so a slow
 * stream reads like typing and a burst (or a late join) catches up within one
 * tick instead of falling behind.
 *
 * Only whole words are shown (cut at whitespace), so a word never appears in
 * halves. `prefers-reduced-motion: reduce` shows every snapshot at once.
 */

/** Expected time to the next snapshot (bridge throttle + tailer poll),
 *  learned from the measured gaps and kept in this range. The floor is the
 *  bridge's own pace: a reveal planned for less would stall between
 *  snapshots; the old floor of 250 ms (snapshots every 0.25–0.5 s) left the
 *  words about two snapshots behind once the bridge got faster. */
const MIN_TICK_MS = 100;
const MAX_TICK_MS = 300;
/** Weight of the newest gap: one late or early snapshot moves the pace only
 *  halfway, so the reveal speed does not jump with the network's jitter. */
const GAP_WEIGHT = 0.5;
/** A backlog this large is finished faster — the reader is behind. */
const BEHIND_CHARS = 800;
const BEHIND_MS = 150;
/** When the answer is already long on mount (chat opened mid-answer), only
 *  its last stretch runs in. */
const INITIAL_REVEAL_CHARS = 200;

function prefersReducedMotion(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

function canAnimate(): boolean {
  return typeof requestAnimationFrame === "function" && !prefersReducedMotion();
}

/** The end of the word at `pos`: the next whitespace at or after it. */
function wordEnd(text: string, pos: number): number {
  for (let i = Math.max(0, Math.floor(pos)); i < text.length; i++) {
    if (/\s/.test(text[i])) return i;
  }
  return text.length;
}

/** The start of the word at `pos` — where a reveal may begin. */
function wordStart(text: string, pos: number): number {
  let i = Math.max(0, Math.min(text.length, pos));
  while (i > 0 && !/\s/.test(text[i - 1])) i--;
  return i;
}

function commonPrefix(a: string, b: string): number {
  const n = Math.min(a.length, b.length);
  let i = 0;
  while (i < n && a[i] === b[i]) i++;
  return i;
}

export function useSmoothReveal(target: string): string {
  const [shown, setShown] = useState(() =>
    canAnimate() ? target.slice(0, wordStart(target, target.length - INITIAL_REVEAL_CHARS)) : target,
  );
  const shownRef = useRef(shown);
  const targetRef = useRef(target);
  const posRef = useRef(shown.length); // fractional reveal position
  const rateRef = useRef(0); // characters per millisecond
  const rafRef = useRef<number | null>(null);
  const lastFrameRef = useRef<number | null>(null);
  const lastSnapshotRef = useRef<number | null>(null);
  const tickRef = useRef(MAX_TICK_MS);

  useEffect(() => {
    targetRef.current = target;
    const show = (text: string) => {
      shownRef.current = text;
      setShown(text);
    };

    if (!canAnimate()) {
      posRef.current = target.length;
      if (shownRef.current !== target) show(target);
      return;
    }

    // The text was rewritten, not extended: keep what still matches.
    if (!target.startsWith(shownRef.current)) {
      const keep = wordStart(target, commonPrefix(target, shownRef.current));
      posRef.current = keep;
      show(target.slice(0, keep));
    }

    // How long until the next snapshot: the measured gaps, smoothed and
    // kept in the bridge's range.
    const now = Date.now();
    if (lastSnapshotRef.current !== null) {
      const gap = now - lastSnapshotRef.current;
      const learned = tickRef.current + GAP_WEIGHT * (gap - tickRef.current);
      tickRef.current = Math.min(MAX_TICK_MS, Math.max(MIN_TICK_MS, learned));
    }
    lastSnapshotRef.current = now;

    const backlog = target.length - posRef.current;
    if (backlog <= 0) return;
    rateRef.current = backlog / (backlog > BEHIND_CHARS ? BEHIND_MS : tickRef.current);

    if (rafRef.current !== null) return; // the running loop picks up the new rate
    lastFrameRef.current = null;
    const frame = (ts: number) => {
      const text = targetRef.current;
      const dt = lastFrameRef.current === null ? 16 : Math.min(100, ts - lastFrameRef.current);
      lastFrameRef.current = ts;
      posRef.current = Math.min(text.length, posRef.current + rateRef.current * dt);
      const end = wordEnd(text, posRef.current);
      if (end > shownRef.current.length) {
        posRef.current = Math.max(posRef.current, end);
        show(text.slice(0, end));
      }
      if (shownRef.current.length >= text.length) {
        rafRef.current = null;
        return;
      }
      rafRef.current = requestAnimationFrame(frame);
    };
    rafRef.current = requestAnimationFrame(frame);
  }, [target]);

  useEffect(
    () => () => {
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    },
    [],
  );

  return shown;
}
