"use client";

/**
 * Reading an answer aloud: ask the server for the sound, play it, stop it.
 * One state (`ReadState`) per button; everything the browser or the server does
 * comes in through `SpeechPlatform`, so a test can play every case.
 *
 * Rules this file keeps:
 * - nothing is asked and no sound exists until somebody taps;
 * - the sound is unlocked inside the tap (`platform.unlock()` before the first
 *   await): iOS plays only what a tap started;
 * - only one answer is active in the whole page: a new start stops the old one,
 *   and so do `stopSpeaking()` (switching chats, starting dictation) and the
 *   button going away (leaving the chat);
 * - a late answer (after stop, a new start or leaving) never plays: every step
 *   checks its `epoch`;
 * - a "no" is told apart: reading aloud is off (service down, no provider) or it
 *   failed (too long, could not speak, no connection, could not play). Nothing
 *   else is tried instead.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Refused, Unreachable } from "@/lib/chatCore/transport";
import { isListening } from "./listening";

/** Plays one sound in an element that a tap has unlocked. */
export interface Player {
  /** Resolves when the sound ended on its own, or was paused from outside (a
   *  call, a locked screen); rejects when it cannot be played. */
  play(blob: Blob): Promise<"ended" | "interrupted">;
  stop(): void;
  time(): { current: number; duration: number };
  /** Frees the element and the sound's address. Can be called twice. */
  release(): void;
}

export interface SpeechPlatform {
  /** Called inside the tap, before any await. */
  unlock(): Player;
  /** The audio (a wav file) for the text of an answer. */
  speak(text: string, o: { language: string; signal: AbortSignal }): Promise<Blob>;
}

export type ReadState =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "playing" }
  | { kind: "off" }
  | { kind: "failed"; why: "too_long" | "failed" };

export interface ReadTime {
  current: number;
  duration: number;
}

/** A failure stays this long. */
export const FAILED_MS = 4_000;
const TICK_MS = 250;
/** The service is off, slow, or not set up: it is "off", not "broken". */
const OFF = new Set(["service_off", "service_slow", "provider_unknown"]);

/** The one active reading in this page, if any. */
let active: { cancel: () => void } | null = null;

/** Stops whatever is loading or playing. Safe to call at any time. */
export function stopSpeaking(): void {
  active?.cancel();
}

function reasonOf(e: unknown): string | null {
  if (e instanceof Refused) return e.reason;
  if (e instanceof Unreachable) return typeof e.said.reason === "string" ? e.said.reason : null;
  return null;
}

export function stateOf(e: unknown): ReadState {
  const reason = reasonOf(e);
  if (reason && OFF.has(reason)) return { kind: "off" };
  if (reason === "too_long") return { kind: "failed", why: "too_long" };
  return { kind: "failed", why: "failed" };
}

export interface ReadAloudOptions {
  /** The answer as it is written (Markdown). The server cleans it for speech. */
  text: string;
  /** Language of the page; the server says its own words ("code block") in it. */
  language: string;
  platform: SpeechPlatform;
}

export function useReadAloud({ text, language, platform }: ReadAloudOptions) {
  const [state, setState] = useState<ReadState>({ kind: "idle" });
  const [time, setTime] = useState<ReadTime>({ current: 0, duration: 0 });
  const epoch = useRef(0);
  const mounted = useRef(true);
  const stateRef = useRef<ReadState>(state);
  const held = useRef<{ player: Player; abort: AbortController; me: { cancel: () => void }; tick?: ReturnType<typeof setInterval> } | null>(null);
  const fade = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const live = useRef({ text, language, platform });
  live.current = { text, language, platform };

  const set = (s: ReadState) => {
    stateRef.current = s;
    if (mounted.current) setState(s);
  };

  /** Lets go of the sound and the request; a late answer is dead after this. */
  const free = useCallback(() => {
    epoch.current += 1;
    const h = held.current;
    held.current = null;
    clearTimeout(fade.current);
    if (!h) return;
    clearInterval(h.tick);
    h.abort.abort();
    h.player.stop();
    h.player.release();
    if (active === h.me) active = null;
  }, []);

  const cancel = useCallback(() => {
    free();
    stateRef.current = { kind: "idle" };
    if (mounted.current) setState(stateRef.current);
    if (mounted.current) setTime({ current: 0, duration: 0 });
  }, [free]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      free();
    };
  }, [free]);

  const end = (mine: number, next: ReadState) => {
    if (epoch.current !== mine) return;
    free();
    set(next);
    if (mounted.current) setTime({ current: 0, duration: 0 });
    if (next.kind === "failed") fade.current = setTimeout(() => set({ kind: "idle" }), FAILED_MS);
  };

  const tap = () => {
    const k = stateRef.current.kind;
    if (k === "loading" || k === "playing") return cancel();
    // The microphone is open: it would record the voice.
    if (isListening()) return;
    // Whatever else is active stops now: one answer at a time.
    stopSpeaking();
    free();
    const mine = epoch.current;
    const abort = new AbortController();
    // Inside the tap, before the first await.
    const player = live.current.platform.unlock();
    const me = { cancel };
    active = me;
    held.current = { player, abort, me };
    set({ kind: "loading" });
    void (async () => {
      try {
        const blob = await live.current.platform.speak(live.current.text, { language: live.current.language, signal: abort.signal });
        if (epoch.current !== mine) return;
        const h = held.current;
        if (!h) return;
        set({ kind: "playing" });
        h.tick = setInterval(() => setTime(player.time()), TICK_MS);
        await player.play(blob);
        end(mine, { kind: "idle" });
      } catch (e) {
        end(mine, stateOf(e));
      }
    })();
  };

  return { state, time, tap };
}
export type ReadAloud = ReturnType<typeof useReadAloud>;
