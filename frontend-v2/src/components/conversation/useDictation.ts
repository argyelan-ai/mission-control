"use client";

/**
 * Dictation in the message field: record, write the words into the draft,
 * smooth them. One state (`DictationState`), everything the browser or the
 * server does comes in through `Platform`, so a test can play every case.
 *
 * Rules this file keeps:
 * - the microphone, the audio meter and every timer are released on every way
 *   out: done, discard, an error, leaving the chat, switching chats;
 * - a late answer (after discard, leaving or a chat switch) never reaches a
 *   draft: every step checks its `epoch`, and `reset` moves it on;
 * - the words go to the caret and nothing is sent; the smoothed text replaces
 *   exactly the dictated piece, and only while the draft is still as it was
 *   written;
 * - a failed call loses nothing: the recording stays in memory.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Refused, Unreachable } from "@/lib/chatCore/transport";
import { insertAt, swapPiece, type Piece } from "./dictationText";

export interface Recording {
  blob: Blob;
  durationMs: number;
}
/** Why a recording is kept and not written: the call failed, nobody answered,
 *  it is too long for the server, or it ended by itself (a call came in). */
export type Why = "failed" | "network" | "too_long" | "interrupted";

export type DictationState =
  | { kind: "idle" }
  | { kind: "checking" }
  | { kind: "recording"; startedAt: number }
  | { kind: "writing"; recording: Recording }
  | { kind: "kept"; recording: Recording; why: Why };

/** The single line above the field. */
export type Line = "off" | "denied" | "insecure" | "unsupported" | "nomic" | "silence" | "limit" | "smoothed" | "original" | "slow";

export interface Mic {
  start(): void;
  /** What was recorded so far; the recorder is stopped. Can be asked twice. */
  stop(): Promise<Blob>;
  /** 0 … 1, the loudness right now. */
  level(): number;
  /** Frees the microphone and the audio context. Can be called twice. */
  release(): void;
  /** The track ended by itself (unplugged, taken by a call). */
  onEnded(cb: () => void): void;
}
export interface Smoothed {
  text: string;
  status: "cleaned" | "unchanged" | "kept_raw";
  reason: string | null;
}
export interface Platform {
  secure(): boolean;
  canRecord(): boolean;
  /** `maxSeconds`: the server's limit for one recording. */
  status(signal: AbortSignal): Promise<{ available: boolean; maxSeconds: number | null }>;
  open(): Promise<Mic>;
  transcribe(rec: Recording, o: { language: string | null; signal: AbortSignal }): Promise<{ text: string }>;
  cleanup(text: string, o: { language: string | null; signal: AbortSignal }): Promise<Smoothed>;
  /** The page goes to the background (a call, the screen off). */
  onHidden(cb: () => void): () => void;
  now(): number;
}

/** The hint comes after this long. */
export const HINT_AFTER_MS = 5 * 60_000;
const METER_EVERY_MS = 100;
/** A second tap this long after the first is a new try, not a double tap. */
export const TAP_AGAIN_MS = 1_500;
/** Bars in the meter. */
export const METER_BARS = 28;

export interface Meter {
  subscribe(cb: () => void): () => void;
  get(): readonly number[];
}

function makeMeter() {
  let levels: readonly number[] = [];
  const subs = new Set<() => void>();
  const meter: Meter = {
    subscribe: (cb) => (subs.add(cb), () => void subs.delete(cb)),
    get: () => levels,
  };
  const set = (next: readonly number[]) => {
    levels = next;
    subs.forEach((cb) => cb());
  };
  return { meter, push: (v: number) => set([...levels, v].slice(-METER_BARS)), clear: () => levels.length && set([]) };
}

/** What became of the call, as the reason the recording is kept. */
export function whyOf(e: unknown): Why {
  if (e instanceof Refused) return e.reason === "too_long" || e.reason === "too_large" ? "too_long" : "failed";
  if (e instanceof Unreachable) return typeof e.said.reason === "string" ? "failed" : "network";
  return "failed";
}

interface After {
  raw: string;
  /** `null`: nothing was smoothed (only the "too slow" line stands). */
  smoothed: string | null;
  showing: "smoothed" | "original";
  piece: Piece;
}

export interface DictationOptions {
  /** Something that changes with the chat: the hook starts clean when it does. */
  scope: unknown;
  /** The draft as it is now. */
  text: string;
  /** Writes the draft and moves the caret to `caret`. */
  put: (text: string, caret: number) => void;
  /** Where the caret stands in the field, if it is known. */
  caret: () => number | null;
  platform: Platform;
  /** `null`: whatever was spoken; the language of the page says nothing about it. */
  language: string | null;
}

export function useDictation({ scope, text, put, caret, platform, language }: DictationOptions) {
  const [state, setState] = useState<DictationState>({ kind: "idle" });
  const [line, setLine] = useState<Line | null>(null);
  const [after, setAfter] = useState<After | null>(null);
  /** Text was just written into the draft (said aloud, not shown). */
  const [inserted, setInserted] = useState(false);
  const [limit, setLimit] = useState<number | null>(null);
  const limitRef = useRef<number | null>(null);
  const stateRef = useRef<DictationState>(state);
  const epoch = useRef(0);
  const closing = useRef(false);
  const askedAt = useRef(0);
  const mic = useRef<Mic | null>(null);
  const aborts = useRef(new Set<AbortController>());
  const timers = useRef<{ hint?: ReturnType<typeof setTimeout>; limit?: ReturnType<typeof setTimeout>; meter?: ReturnType<typeof setInterval>; hidden?: () => void }>({});
  const textRef = useRef(text);
  textRef.current = text;
  const live = useRef({ put, caret, platform, language });
  live.current = { put, caret, platform, language };
  const meterBox = useMemo(makeMeter, []);

  const set = (s: DictationState) => {
    stateRef.current = s;
    setState(s);
  };
  const idle = () => stateRef.current.kind === "idle";

  /** Frees everything that is held; a late answer is dead after this. */
  const free = useCallback(() => {
    epoch.current += 1;
    closing.current = false;
    aborts.current.forEach((a) => a.abort());
    aborts.current.clear();
    const t = timers.current;
    clearTimeout(t.hint);
    clearTimeout(t.limit);
    clearInterval(t.meter);
    t.hidden?.();
    timers.current = {};
    mic.current?.release();
    mic.current = null;
    meterBox.clear();
  }, [meterBox]);
  const reset = useCallback(() => {
    free();
    stateRef.current = { kind: "idle" };
    setState(stateRef.current);
    setLine(null);
    setAfter(null);
    setInserted(false);
  }, [free]);
  // Leaving the chat, switching chats: the same as discarding.
  useEffect(() => reset, [scope, reset]);

  const guarded = <T,>(mine: number, signalOwner: AbortController, work: Promise<T>) =>
    work.finally(() => aborts.current.delete(signalOwner)).then((v) => (epoch.current === mine ? v : undefined));

  const smooth = async (raw: string, piece: Piece, mine: number) => {
    const ctrl = new AbortController();
    aborts.current.add(ctrl);
    let out: Smoothed;
    try {
      const got = await guarded(mine, ctrl, live.current.platform.cleanup(raw, { language: live.current.language, signal: ctrl.signal }));
      if (!got) return;
      out = got;
    } catch {
      return;
    }
    // The draft moved on since the words were written: nothing is replaced.
    if (textRef.current !== piece.text) return;
    if (out.status === "cleaned" && out.text.trim() && out.text !== raw) {
      const next = swapPiece(piece, out.text);
      textRef.current = next.text;
      live.current.put(next.text, next.end);
      setAfter({ raw, smoothed: out.text, showing: "smoothed", piece: next });
      if (idle()) setLine("smoothed");
    } else if (out.reason === "too_slow" && idle()) {
      setAfter({ raw, smoothed: null, showing: "original", piece });
      setLine("slow");
    }
  };

  const write = async (rec: Recording) => {
    const mine = epoch.current;
    const ctrl = new AbortController();
    aborts.current.add(ctrl);
    closing.current = false;
    set({ kind: "writing", recording: rec });
    setLine(null);
    try {
      const got = await guarded(mine, ctrl, live.current.platform.transcribe(rec, { language: live.current.language, signal: ctrl.signal }));
      if (!got) return;
      const raw = got.text.trim();
      if (!raw) {
        set({ kind: "idle" });
        setLine("silence");
        return;
      }
      const piece = insertAt(textRef.current, live.current.caret(), raw);
      textRef.current = piece.text;
      live.current.put(piece.text, piece.end);
      set({ kind: "idle" });
      setInserted(true);
      void smooth(raw, piece, mine);
    } catch (e) {
      if (epoch.current !== mine) return;
      set({ kind: "kept", recording: rec, why: whyOf(e) });
    }
  };

  /** Stops the recorder and the timers; hands back what was recorded. */
  const stopRecording = async (mine: number): Promise<Recording | null> => {
    const m = mic.current;
    const s = stateRef.current;
    if (!m || s.kind !== "recording" || closing.current) return null;
    closing.current = true;
    const t = timers.current;
    clearTimeout(t.hint);
    clearTimeout(t.limit);
    clearInterval(t.meter);
    t.hidden?.();
    timers.current = {};
    const took = live.current.platform.now() - s.startedAt;
    const blob = await m.stop();
    if (epoch.current !== mine) return null;
    m.release();
    mic.current = null;
    meterBox.clear();
    // The server refuses a length above its limit: the clock may be a tick ahead.
    return { blob, durationMs: limitRef.current ? Math.min(took, limitRef.current * 1000) : took };
  };

  const done = async () => {
    const mine = epoch.current;
    const rec = await stopRecording(mine);
    if (!rec) return;
    if (rec.blob.size === 0) {
      closing.current = false;
      set({ kind: "idle" });
      return setLine("silence");
    }
    void write(rec);
  };
  const interrupted = async (mine: number) => {
    const rec = await stopRecording(mine);
    if (!rec) return;
    closing.current = false;
    if (rec.blob.size === 0) {
      set({ kind: "idle" });
      return setLine("silence");
    }
    set({ kind: "kept", recording: rec, why: "interrupted" });
  };

  const tap = async () => {
    const p = live.current.platform;
    // The question for the microphone may never be answered (an installed web
    // app on iOS can swallow it): a later tap asks again.
    const again = stateRef.current.kind === "checking" && p.now() - askedAt.current >= TAP_AGAIN_MS;
    if (stateRef.current.kind !== "idle" && !again) return;
    askedAt.current = p.now();
    // The smoothing of the piece before is over: it would move the caret now.
    free();
    setLine(null);
    setAfter(null);
    setInserted(false);
    if (!p.secure()) return setLine("insecure");
    if (!p.canRecord()) return setLine("unsupported");
    const mine = epoch.current;
    const ctrl = new AbortController();
    aborts.current.add(ctrl);
    set({ kind: "checking" });
    let max: number | null = null;
    try {
      const st = await p.status(ctrl.signal);
      aborts.current.delete(ctrl);
      if (epoch.current !== mine) return;
      if (!st.available) {
        set({ kind: "idle" });
        return setLine("off");
      }
      max = st.maxSeconds;
    } catch {
      aborts.current.delete(ctrl);
      if (epoch.current !== mine) return;
      set({ kind: "idle" });
      return setLine("off");
    }
    let got: Mic;
    try {
      got = await p.open();
    } catch (e) {
      if (epoch.current !== mine) return;
      set({ kind: "idle" });
      const name = (e as { name?: string } | null)?.name;
      return setLine(name === "NotAllowedError" || name === "SecurityError" ? "denied" : "nomic");
    }
    if (epoch.current !== mine) return got.release();
    mic.current = got;
    try {
      got.start();
    } catch {
      free();
      set({ kind: "idle" });
      return setLine("nomic");
    }
    limitRef.current = max;
    setLimit(max);
    got.onEnded(() => void interrupted(mine));
    const t = timers.current;
    t.meter = setInterval(() => meterBox.push(got.level()), METER_EVERY_MS);
    t.hidden = p.onHidden(() => void interrupted(mine));
    if (max === null || max * 1000 > HINT_AFTER_MS) t.hint = setTimeout(() => setLine("limit"), HINT_AFTER_MS);
    if (max !== null) t.limit = setTimeout(() => void done(), max * 1000);
    set({ kind: "recording", startedAt: p.now() });
  };

  const discard = () => {
    if (stateRef.current.kind === "idle") return;
    reset();
  };
  const retry = () => {
    const s = stateRef.current;
    if (s.kind === "kept" && s.why !== "too_long") void write(s.recording);
  };
  const toggle = () => {
    if (!after?.smoothed || textRef.current !== after.piece.text) return;
    const showing = after.showing === "smoothed" ? "original" : "smoothed";
    const next = swapPiece(after.piece, showing === "original" ? after.raw : after.smoothed);
    textRef.current = next.text;
    live.current.put(next.text, next.end);
    setAfter({ ...after, showing, piece: next });
    setLine(showing);
  };

  // Typing or sending changes the draft: what was smoothed is not offered any more.
  useEffect(() => {
    if (!after || text === after.piece.text) return;
    setAfter(null);
    setLine((l) => (l === "smoothed" || l === "original" || l === "slow" ? null : l));
  }, [text, after]);

  return {
    state,
    line,
    /** Enter and Send wait while this is true. Not while the microphone is only
     *  asked for: that answer may never come, and nothing is recorded yet. */
    busy: state.kind !== "idle" && state.kind !== "checking",
    /** Minutes of the server's limit, for the hint. */
    limitMinutes: limit ? Math.max(1, Math.round(limit / 60)) : null,
    inserted,
    canToggle: !!after?.smoothed,
    meter: meterBox.meter,
    tap: () => void tap(),
    done: () => void done(),
    discard,
    retry,
    toggle,
  };
}
export type Dictation = ReturnType<typeof useDictation>;
