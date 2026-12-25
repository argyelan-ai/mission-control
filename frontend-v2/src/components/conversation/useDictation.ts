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
 * - a failed call loses nothing: the recording stays in memory;
 * - starting to record stops an answer that is being read aloud;
 * - the recogniser is the one chosen in Settings (`provider`), for the live
 *   text, the whole recording and a retry alike: nothing switches to another
 *   one by itself;
 * - a live recogniser (the browser streams to it, billed per second) is
 *   disconnected on every way out, and after `PAUSE_LIMIT_MS` without a new
 *   word; a lost connection keeps the words in the field and the recording.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Refused, Unreachable } from "@/lib/chatCore/transport";
import { findPiece, insertAt, swapPiece, type Piece } from "./dictationText";
import { setListening } from "./listening";
import { stopSpeaking } from "./readAloud";
import { ScribeSession, type ScribeEnd, type SocketLike } from "./scribeSession";

export interface Recording {
  blob: Blob;
  durationMs: number;
}
/** Why a recording is kept and not written: the call failed, nobody answered,
 *  it is too long for the server, it ended by itself (a call came in, the app
 *  went to the background), or the live connection was lost. */
export type Why = "failed" | "network" | "too_long" | "interrupted" | "lost";
/** Where the recogniser runs: the operator's own machine, or a cloud service. */
export type Where = "home" | "cloud";

export type DictationState =
  | { kind: "idle" }
  | { kind: "checking" }
  | { kind: "recording"; startedAt: number; provider: string | null; where: Where; live: boolean }
  | { kind: "writing"; recording: Recording }
  /** `piece`: the live words already put into the draft; `before`: the draft
   *  before them (Discard brings it back). `reason`: why the connection ended. */
  | { kind: "kept"; recording: Recording; why: Why; reason?: string; piece?: Piece; before?: string };

/** The single line above the field. */
export type Line =
  | "off" | "denied" | "insecure" | "unsupported" | "nomic" | "silence" | "limit" | "smoothed" | "original" | "slow"
  | "keyMissing" | "keyRefused" | "quota" | "unreachable" | "busy" | "pause";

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
  /** The sound as numbers (for the live text). Missing where the browser cannot
   *  give it: the recording is then written as a whole when it is done. */
  onPcm?(cb: (samples: Float32Array, rate: number) => void): void;
  /** Hands over the sound that is still held back (less than one piece), through
   *  `onPcm`; settles when that is done. */
  tail?(): Promise<void>;
}
export interface Smoothed {
  text: string;
  status: "cleaned" | "unchanged" | "kept_raw";
  reason: string | null;
}
export interface Status {
  available: boolean;
  /** The server's limit for one recording. */
  maxSeconds: number | null;
  /** The browser streams to this recogniser itself (live text). */
  live?: boolean;
  where?: Where;
  provider?: string;
  /** Why it is not available (`key_missing`, `provider_unknown`, …). */
  reason?: string;
}
/** What the browser needs to stream to a live recogniser: never its key. */
export interface LiveTicket {
  token: string;
  url: string;
  modelId: string;
}
export interface Platform {
  secure(): boolean;
  canRecord(): boolean;
  /** `provider`: the recogniser chosen in Settings (`null`: the server's default). */
  status(signal: AbortSignal, provider: string | null): Promise<Status>;
  /** A single-use token for a live recogniser. */
  liveToken?(provider: string, signal: AbortSignal): Promise<LiveTicket>;
  /** Opens the socket to a live recogniser. */
  connect?(url: string): SocketLike;
  /** Called inside the tap, before anything is awaited (Safari wants that for audio). */
  prime?(): void;
  /** Frees what `prime` made when no microphone was opened after all. */
  unprime?(): void;
  open(): Promise<Mic>;
  transcribe(rec: Recording, o: { language: string | null; signal: AbortSignal; provider: string | null }): Promise<{ text: string }>;
  cleanup(text: string, o: { language: string | null; signal: AbortSignal }): Promise<Smoothed>;
  /** The page goes to the background (a call, the screen off). */
  onHidden(cb: () => void): () => void;
  /** The page is in the background right now. */
  hidden?(): boolean;
  now(): number;
}

/** The hint comes after this long. */
export const HINT_AFTER_MS = 5 * 60_000;
const METER_EVERY_MS = 100;
/** A second tap this long after the first is a new try, not a double tap. */
export const TAP_AGAIN_MS = 1_500;
/** Bars in the meter. */
export const METER_BARS = 28;
/**
 * A live recogniser is billed per second, silence included. After this long
 * without a new word the dictation ends as if Done was tapped (the words stay,
 * nothing is sent). 30 s: the recogniser itself commits after 1.5 s of quiet,
 * a pause to think rarely passes 10 s, and a forgotten microphone costs at most
 * half a minute.
 */
export const PAUSE_LIMIT_MS = 30_000;
const PAUSE_CHECK_MS = 1_000;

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

/** What the field shows while the live text runs: the draft split where the
 *  words go, the firm words and the grey ones. */
export interface LiveText {
  before: string;
  firm: string;
  grey: string;
  after: string;
}
export interface LiveStore {
  subscribe(cb: () => void): () => void;
  get(): LiveText | null;
}
function makeLiveStore() {
  let value: LiveText | null = null;
  const subs = new Set<() => void>();
  const store: LiveStore = { subscribe: (cb) => (subs.add(cb), () => void subs.delete(cb)), get: () => value };
  return {
    store,
    set: (next: LiveText | null) => {
      if (next === value || (next && value && next.before === value.before && next.firm === value.firm && next.grey === value.grey && next.after === value.after)) return;
      value = next;
      subs.forEach((cb) => cb());
    },
  };
}

/** The stable reason a call to the server gave, or what not answering means. */
export function reasonOf(e: unknown): string {
  if (e instanceof Refused) return e.reason;
  if (e instanceof Unreachable && typeof e.said.reason === "string") return e.said.reason;
  return "service_unreachable";
}
const LINE_OF: Record<string, Line> = {
  key_missing: "keyMissing",
  key_refused: "keyRefused",
  quota_used_up: "quota",
  service_unreachable: "unreachable",
  service_busy: "busy",
  too_many: "busy",
};
const lineOf = (reason: string | undefined): Line => (reason && LINE_OF[reason]) || "off";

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
  /** The chat is left while live words show: the draft with them, for that chat. */
  onLeave?: (text: string) => void;
  /** Where the caret stands in the field, if it is known. */
  caret: () => number | null;
  platform: Platform;
  /** `null`: whatever was spoken; the language of the page says nothing about it. */
  language: string | null;
  /** False: no clean-up request, the raw text stays as spoken. */
  smooth: boolean;
  /** The recogniser chosen in Settings; `null`: the server's default. */
  provider?: string | null;
  /** The person's own words for a live recogniser (none: `[]`). */
  keyterms?: readonly string[];
}

export function useDictation({ scope, text, put, onLeave, caret, platform, language, smooth, provider = null, keyterms = [] }: DictationOptions) {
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
  /** Done waits for the last piece of sound. */
  const handing = useRef(false);
  const askedAt = useRef(0);
  const mic = useRef<Mic | null>(null);
  const aborts = useRef(new Set<AbortController>());
  const timers = useRef<{ hint?: ReturnType<typeof setTimeout>; limit?: ReturnType<typeof setTimeout>; meter?: ReturnType<typeof setInterval>; pause?: ReturnType<typeof setInterval>; hidden?: () => void }>({});
  const textRef = useRef(text);
  textRef.current = text;
  const live = useRef({ put, caret, platform, language, smooth, provider, keyterms });
  live.current = { put, caret, platform, language, smooth, provider, keyterms };
  const meterBox = useMemo(makeMeter, []);
  const liveBox = useMemo(makeLiveStore, []);
  const liveText = useRef<ScribeSession | null>(null);
  /** The recogniser of the dictation that runs (fixed at its start). */
  const usedProvider = useRef<string | null>(null);
  const [recogniser, setRecogniser] = useState<string | null>(null);
  /** Where the live words will go: the caret when the recording began. */
  const liveCaret = useRef<number | null>(null);

  const set = (s: DictationState) => {
    stateRef.current = s;
    setListening(stateRef, s.kind === "checking" || s.kind === "recording");
    setState(s);
    // The live words leave the field when the text is written, or when there is none.
    if (s.kind !== "recording" && s.kind !== "writing") liveBox.set(null);
  };
  const idle = () => stateRef.current.kind === "idle";

  /** Frees everything that is held; a late answer is dead after this. */
  const free = useCallback(() => {
    epoch.current += 1;
    closing.current = false;
    handing.current = false;
    aborts.current.forEach((a) => a.abort());
    aborts.current.clear();
    const t = timers.current;
    clearTimeout(t.hint);
    clearTimeout(t.limit);
    clearInterval(t.meter);
    clearInterval(t.pause);
    t.hidden?.();
    timers.current = {};
    mic.current?.release();
    mic.current = null;
    meterBox.clear();
    liveText.current?.close();
    liveText.current = null;
    liveBox.set(null);
    live.current.platform.unprime?.();
  }, [meterBox, liveBox]);
  const reset = useCallback(() => {
    free();
    stateRef.current = { kind: "idle" };
    setListening(stateRef, false);
    setState(stateRef.current);
    setLine(null);
    setAfter(null);
    setInserted(false);
  }, [free]);
  /** Of the last commit: on a chat switch the refs above are the next chat's already. */
  const leaving = useRef({ text, onLeave });
  // Leaving the chat, switching chats: everything stops and a recording is gone.
  // Words the person has seen in the field stay in the draft they were said for.
  useEffect(() => () => {
    const said = liveText.current?.text().trim();
    const { text: draft, onLeave: keepFor } = leaving.current;
    if (said) keepFor?.(insertAt(draft, liveCaret.current, said).text);
    reset();
  }, [scope, reset]);
  useEffect(() => void (leaving.current = { text, onLeave }), [text, onLeave]);

  const guarded = <T,>(mine: number, signalOwner: AbortController, work: Promise<T>) =>
    work.finally(() => aborts.current.delete(signalOwner)).then((v) => (epoch.current === mine ? v : undefined));

  const smoothText = async (raw: string, piece: Piece, mine: number) => {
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

  /** `finishing`: the live text asked to end; its answer is used when it can be
   *  trusted, else the whole recording is written by the same recogniser.
   *  `replace`: live words already in the draft that this text takes the place
   *  of (Recognise again). `paused`: it ended by the pause limit. */
  const write = async (rec: Recording, o: { finishing?: { text: Promise<ScribeEnd>; heard: () => number; caret: number | null }; replace?: Piece; before?: string; paused?: boolean } = {}) => {
    const { finishing, replace, before, paused } = o;
    const mine = epoch.current;
    const ctrl = new AbortController();
    aborts.current.add(ctrl);
    closing.current = false;
    set({ kind: "writing", recording: rec });
    setLine(null);
    try {
      let got: { text: string } | undefined;
      let caretAt: number | null = null;
      if (finishing) {
        const end = await finishing.text;
        if (epoch.current !== mine) return;
        const text = end.text;
        if (!end.complete) {
          // The last words were never confirmed: what was recognised goes into
          // the draft and the recording stays, exactly like a lost connection.
          liveText.current = null;
          liveBox.set(null);
          aborts.current.delete(ctrl);
          return place(rec, "lost", end.lost ?? "unconfirmed", text, finishing.caret);
        }
        // Sound that never arrived (a suspended audio context) must not become
        // "nothing heard": the whole recording is asked for instead.
        const trusted = text !== "" || finishing.heard() >= rec.durationMs * 0.7 || rec.durationMs <= 1500;
        if (trusted) {
          got = { text };
          caretAt = finishing.caret;
        }
        liveText.current = null;
        if (!trusted) liveBox.set(null);
      }
      got ??= await guarded(mine, ctrl, live.current.platform.transcribe(rec, { language: live.current.language, signal: ctrl.signal, provider: usedProvider.current }));
      if (!got) return;
      if (caretAt === null) caretAt = live.current.caret();
      const raw = got.text.trim();
      if (!raw) {
        set({ kind: "idle" });
        setLine("silence");
        return;
      }
      const old = replace && findPiece(replace, textRef.current);
      const piece = old ? swapPiece(old, raw) : insertAt(textRef.current, caretAt, raw);
      textRef.current = piece.text;
      live.current.put(piece.text, piece.end);
      set({ kind: "idle" });
      setInserted(true);
      if (paused) setLine("pause");
      if (live.current.smooth) void smoothText(raw, piece, mine);
    } catch (e) {
      if (epoch.current !== mine) return;
      set({ kind: "kept", recording: rec, why: whyOf(e), ...(replace ? { piece: replace, before } : {}) });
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
    clearInterval(t.pause);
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

  const done = async (paused = false) => {
    const mine = epoch.current;
    if (stateRef.current.kind !== "recording" || closing.current) return;
    // The live text ends first: its last commit goes out while the recorder stops.
    const lt = liveText.current;
    if (lt && !lt.lost && mic.current?.tail) {
      // The end of the last word is still with the microphone.
      if (handing.current) return;
      handing.current = true;
      await mic.current.tail();
      // Discarded, taken away or lost meanwhile: that has dealt with the words.
      if (epoch.current !== mine) return;
      handing.current = false;
      if (stateRef.current.kind !== "recording" || closing.current) return;
    }
    const finishing = lt && !lt.lost ? { text: lt.finish(), heard: () => lt.heardMs, caret: liveCaret.current } : undefined;
    const rec = await stopRecording(mine);
    if (!rec) return;
    if (rec.blob.size === 0 && !finishing) {
      closing.current = false;
      set({ kind: "idle" });
      return setLine("silence");
    }
    void write(rec, { finishing, paused });
  };

  /** The recording ended without Done: a call came in, the app went to the
   *  background, or the live connection was lost. The recording is kept; live
   *  words already recognised go into the draft at once, so nothing is lost. */
  const interrupted = async (mine: number, why: "interrupted" | "lost", reason?: string) => {
    // Done is under way and has the words and the recording.
    if (closing.current) return;
    const lt = liveText.current;
    const said = lt ? lt.text() : "";
    lt?.close();
    liveText.current = null;
    liveBox.set(null);
    const rec = await stopRecording(mine);
    if (!rec) return;
    closing.current = false;
    place(rec, why, reason, said, liveCaret.current);
  };

  /** Live words go into the draft at `caret`; the recording is kept so the
   *  person can keep, recognise again or discard (which restores the draft). */
  const place = (rec: Recording, why: "interrupted" | "lost", reason: string | undefined, said: string, caret: number | null) => {
    let placed: { piece: Piece; before: string } | null = null;
    if (said) {
      const before = textRef.current;
      const piece = insertAt(before, caret, said);
      textRef.current = piece.text;
      live.current.put(piece.text, piece.end);
      placed = { piece, before };
    }
    if (rec.blob.size === 0 && !placed) {
      set({ kind: "idle" });
      return setLine("silence");
    }
    set({ kind: "kept", recording: rec, why, ...(reason ? { reason } : {}), ...(placed ?? {}) });
  };

  const tap = async () => {
    const p = live.current.platform;
    // The question for the microphone may never be answered (an installed web
    // app on iOS can swallow it): a later tap asks again.
    const again = stateRef.current.kind === "checking" && p.now() - askedAt.current >= TAP_AGAIN_MS;
    if (stateRef.current.kind !== "idle" && !again) return;
    askedAt.current = p.now();
    // The microphone must not hear the machine: an answer that is read stops.
    stopSpeaking();
    // The smoothing of the piece before is over: it would move the caret now.
    free();
    setLine(null);
    setAfter(null);
    setInserted(false);
    if (!p.secure()) return setLine("insecure");
    if (!p.canRecord()) return setLine("unsupported");
    p.prime?.();
    const mine = epoch.current;
    const ctrl = new AbortController();
    aborts.current.add(ctrl);
    set({ kind: "checking" });
    const chosen = live.current.provider;
    usedProvider.current = chosen;
    let st: Status;
    try {
      st = await p.status(ctrl.signal, chosen);
      if (epoch.current !== mine) return;
      setRecogniser(st.provider ?? chosen);
      if (!st.available) {
        aborts.current.delete(ctrl);
        p.unprime?.();
        set({ kind: "idle" });
        return setLine(lineOf(st.reason));
      }
    } catch {
      aborts.current.delete(ctrl);
      if (epoch.current !== mine) return;
      p.unprime?.();
      set({ kind: "idle" });
      return setLine("off");
    }
    const max = st.maxSeconds;
    const wantsLive = !!st.live && !!p.liveToken && !!p.connect;
    // The token is asked for while the microphone opens; a "no" ends both.
    const ticket = wantsLive ? p.liveToken!(st.provider ?? chosen ?? "", ctrl.signal).then((t) => ({ t }), (e: unknown) => ({ e })) : null;
    let got: Mic;
    try {
      got = await p.open();
    } catch (e) {
      ctrl.abort();
      aborts.current.delete(ctrl);
      if (epoch.current !== mine) return;
      set({ kind: "idle" });
      const name = (e as { name?: string } | null)?.name;
      return setLine(name === "NotAllowedError" || name === "SecurityError" ? "denied" : "nomic");
    }
    if (epoch.current !== mine) return got.release();
    mic.current = got;
    // Live text only where the browser gives the sound as numbers; else the
    // recording is written whole by the same recogniser when it is done.
    let session: ScribeSession | null = null;
    if (ticket && got.onPcm) {
      const answer = await ticket;
      aborts.current.delete(ctrl);
      if (epoch.current !== mine) return;
      if (p.hidden?.()) {
        // Left before it began: nothing is opened that is paid by the second.
        free();
        return set({ kind: "idle" });
      }
      if ("e" in answer) {
        free();
        set({ kind: "idle" });
        return setLine(lineOf(reasonOf(answer.e)));
      }
      session = new ScribeSession({ url: answer.t.url, token: answer.t.token, modelId: answer.t.modelId, language: live.current.language, keyterms: live.current.keyterms, connect: (u) => p.connect!(u), now: () => p.now() });
    } else {
      ctrl.abort();
      aborts.current.delete(ctrl);
    }
    try {
      got.start();
    } catch {
      session?.close();
      free();
      set({ kind: "idle" });
      return setLine("nomic");
    }
    limitRef.current = max;
    setLimit(max);
    got.onEnded(() => void interrupted(mine, "interrupted"));
    if (session) {
      const lt = session;
      liveText.current = lt;
      liveCaret.current = live.current.caret();
      const show = () => {
        const v = lt.get();
        const mid = [v.firm, v.grey].filter(Boolean).join(" ");
        const draft = textRef.current;
        if (!mid) {
          const at = Math.min(Math.max(liveCaret.current ?? draft.length, 0), draft.length);
          return liveBox.set({ before: draft.slice(0, at), firm: "", grey: "", after: draft.slice(at) });
        }
        const piece = insertAt(draft, liveCaret.current, mid);
        const firmEnd = piece.start + v.firm.length;
        liveBox.set({ before: piece.text.slice(0, piece.start), firm: piece.text.slice(piece.start, firmEnd), grey: piece.text.slice(firmEnd, piece.end), after: piece.text.slice(piece.end) });
      };
      lt.subscribe(show);
      lt.onLost((reason) => void interrupted(mine, "lost", reason));
      show();
      got.onPcm!((samples, rate) => lt.push(samples, rate));
      timers.current.pause = setInterval(() => {
        if (p.now() - lt.lastWordsAt >= PAUSE_LIMIT_MS) void done(true);
      }, PAUSE_CHECK_MS);
    }
    const t = timers.current;
    t.meter = setInterval(() => meterBox.push(got.level()), METER_EVERY_MS);
    t.hidden = p.onHidden(() => void interrupted(mine, "interrupted"));
    if (max === null || max * 1000 > HINT_AFTER_MS) t.hint = setTimeout(() => setLine("limit"), HINT_AFTER_MS);
    if (max !== null) t.limit = setTimeout(() => void done(), max * 1000);
    set({ kind: "recording", startedAt: p.now(), provider: st.provider ?? chosen, where: st.where ?? "home", live: !!session });
  };

  const discard = () => {
    const s = stateRef.current;
    if (s.kind === "idle") return;
    // Live words that went into the draft leave it again, while it is unchanged.
    if (s.kind === "kept" && s.piece && s.before !== undefined && textRef.current === s.piece.text) {
      textRef.current = s.before;
      live.current.put(s.before, Math.min(s.piece.start, s.before.length));
    }
    reset();
  };
  /** The text in the field stays as it is; the kept recording is dropped. */
  const keep = () => {
    if (stateRef.current.kind === "kept") reset();
  };
  const retry = () => {
    const s = stateRef.current;
    if (s.kind === "kept" && s.why !== "too_long") void write(s.recording, { replace: s.piece, before: s.before });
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
    /** The name of the recogniser the last dictation used (for its lines). */
    recogniser,
    canToggle: !!after?.smoothed,
    meter: meterBox.meter,
    /** The words of the live text, while it runs; `null` when it does not. */
    liveText: liveBox.store,
    tap: () => void tap(),
    done: () => void done(),
    discard,
    keep,
    retry,
    toggle,
  };
}
export type Dictation = ReturnType<typeof useDictation>;
