/**
 * One live dictation with ElevenLabs' realtime recogniser: the browser streams
 * the microphone to the socket with a single-use token from the backend (the
 * key never comes here) and gets the words back while speaking.
 *
 * - a `partial_transcript` is GREY (it may still change; the next one replaces
 *   it), a `committed_transcript` is FIRM and is never changed again;
 * - `finish()` sends what is left with `commit: true` and closes once every
 *   sound sent is covered by a commit (see `finish`); if the time runs out
 *   first, what was shown is the answer, marked `complete: false`;
 * - `close()` drops the connection at once: billing is per second, so every
 *   way out closes it;
 * - a drop or an error message ends the session as `lost` with a stable reason;
 *   the words so far stay readable (`text()`).
 *
 * Protocol (all from the AsyncAPI on
 * https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime,
 * read 2026-12-24): query `model_id`, `token`, `audio_format`, `language_code`,
 * `commit_strategy`, `keyterms` (repeated); client message `input_audio_chunk`
 * with `audio_base_64`, `commit`, `sample_rate`; server messages
 * `session_started`, `partial_transcript`, `committed_transcript` and the error
 * types (`auth_error`, `quota_exceeded`, …). VAD commit for a microphone and
 * 0.1–1 s chunks: https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies
 * Keyterm limits for realtime (100 terms, 1000 characters in total):
 * https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/batch/keyterm-prompting
 *
 * Nothing here keeps sound after it was sent, and nothing is logged.
 */
import { LIVE_RATE, Resampler, pcm16Base64 } from "./livePcm";

/** 100 ms of 16 kHz sound per message. */
export const CHUNK_SAMPLES = LIVE_RATE / 10;
/** A 100 ms piece above this RMS counts as speech for the ending rule. */
const LOUD_RMS = 0.01;
/** The server's VAD closes a segment after this much quiet (its documented
 *  default `vad_silence_threshold_secs`, set explicitly in the URL). */
const VAD_SILENCE_S = 1.5;
/** After the commit that covers all speech, Done waits this long for a late
 *  word before it trusts that nothing more comes. */
const FINISH_GRACE_MS = 300;
/** Sound held while the connection opens (more is dropped from the front). */
const HOLD_SAMPLES = LIVE_RATE * 15;
const MAX_KEYTERMS = 100;
const MAX_KEYTERM_CHARS = 1000;

export interface SocketLike {
  readonly readyState: number;
  send(data: string): void;
  close(code?: number): void;
  onopen: (() => void) | null;
  onmessage: ((e: { data: unknown }) => void) | null;
  onclose: ((e: { code: number }) => void) | null;
  onerror: (() => void) | null;
}

/** Why a session ended without being asked to. */
export type LostReason = "connection_lost" | "key_refused" | "quota_used_up" | "service_busy" | "time_limit" | "terms" | "service_failed";

const ERRORS: Record<string, LostReason> = {
  auth_error: "key_refused",
  quota_exceeded: "quota_used_up",
  rate_limited: "service_busy",
  queue_overflow: "service_busy",
  resource_exhausted: "service_busy",
  commit_throttled: "service_busy",
  session_time_limit_exceeded: "time_limit",
  unaccepted_terms: "terms",
  insufficient_audio_activity: "connection_lost",
  transcriber_error: "service_failed",
  input_error: "service_failed",
  invalid_request: "service_failed",
  chunk_size_exceeded: "service_failed",
  error: "service_failed",
};

export interface ScribeOptions {
  url: string;
  token: string;
  modelId: string;
  /** `null`: the recogniser finds the language itself. */
  language: string | null;
  /** The person's own words to recognise better; cut to the documented limits. */
  keyterms: readonly string[];
  connect(url: string): SocketLike;
  now(): number;
  /** The socket must have started the session within this long. */
  openTimeoutMs?: number;
  /** Done waits at most this long for the commits that cover the sound. */
  finishTimeoutMs?: number;
}

/** At most 100 terms and 1000 characters in total, no empties, no doubles. */
export function clampKeyterms(terms: readonly string[]): string[] {
  const out: string[] = [];
  let chars = 0;
  for (const raw of terms) {
    const t = raw.trim();
    if (!t || out.includes(t)) continue;
    if (out.length >= MAX_KEYTERMS || chars + t.length > MAX_KEYTERM_CHARS) break;
    out.push(t);
    chars += t.length;
  }
  return out;
}

export function scribeUrl(o: Pick<ScribeOptions, "url" | "token" | "modelId" | "language" | "keyterms">): string {
  const u = new URL(o.url);
  u.searchParams.set("model_id", o.modelId);
  u.searchParams.set("token", o.token);
  u.searchParams.set("audio_format", "pcm_16000");
  u.searchParams.set("commit_strategy", "vad");
  u.searchParams.set("vad_silence_threshold_secs", String(VAD_SILENCE_S));
  if (o.language) u.searchParams.set("language_code", o.language);
  for (const k of clampKeyterms(o.keyterms)) u.searchParams.append("keyterms", k);
  return u.toString();
}

export interface ScribeView {
  firm: string;
  grey: string;
}

/** The end of a dictation: the text, and whether every sound sent was
 *  covered by a commit (`false`: the last words may be missing). */
export interface ScribeEnd {
  text: string;
  complete: boolean;
  /** Set when the connection ended while Done waited. */
  lost?: LostReason;
}

const join = (...parts: string[]) => parts.map((p) => p.trim()).filter(Boolean).join(" ");

export class ScribeSession {
  private readonly sock: SocketLike;
  private resampler: Resampler | null = null;
  private pending = new Float32Array(0);
  private started = false;
  private ended = false;
  private view: ScribeView = { firm: "", grey: "" };
  /**
   * Speech segments sent and not yet answered by a commit. The protocol has no
   * id that ties a commit to the sound it covers (`segment_index` only comes
   * with diarisation or session resume), so the browser counts segments the
   * way the server's VAD cuts them: speech after at least VAD_SILENCE_S of
   * quiet (or after everything was committed) opens a new one; every commit
   * closes the oldest. Done ends only when none is open and nothing is grey.
   */
  private open = 0;
  private inSegment = false;
  private quietRun = 0;
  private listeners = new Set<() => void>();
  private lostListeners = new Set<(r: LostReason) => void>();
  private finishing: ((end: ScribeEnd) => void) | null = null;
  private grace: ReturnType<typeof setTimeout> | null = null;
  private timers: ReturnType<typeof setTimeout>[] = [];
  /** Why it ended by itself; `null` while it runs or after a normal end. */
  lost: LostReason | null = null;
  /** When the words last changed (the pause limit reads it). */
  lastWordsAt: number;
  private samples16k = 0;
  /** How much sound came in, in ms: a silent audio context shows here. */
  get heardMs(): number {
    return (this.samples16k / LIVE_RATE) * 1000;
  }

  constructor(private readonly o: ScribeOptions) {
    this.lastWordsAt = o.now();
    this.sock = o.connect(scribeUrl(o));
    this.sock.onmessage = (e) => this.message(e.data);
    this.sock.onclose = () => this.lose("connection_lost");
    this.sock.onerror = () => {};
    this.timers.push(setTimeout(() => !this.started && this.lose("connection_lost"), o.openTimeoutMs ?? 8000));
  }

  subscribe = (cb: () => void) => (this.listeners.add(cb), () => void this.listeners.delete(cb));
  onLost = (cb: (r: LostReason) => void) => void this.lostListeners.add(cb);
  get = (): ScribeView => this.view;
  /** Everything recognised so far, firm and grey. */
  text = (): string => join(this.view.firm, this.view.grey);

  /** Sound of the microphone at the device's own rate. */
  push(samples: Float32Array, rate: number): void {
    if (this.ended || this.finishing) return;
    this.resampler ??= new Resampler(rate);
    const out = this.resampler.push(samples);
    this.samples16k += out.length;
    const next = new Float32Array(this.pending.length + out.length);
    next.set(this.pending);
    next.set(out, this.pending.length);
    this.pending = next.length > HOLD_SAMPLES ? next.slice(next.length - HOLD_SAMPLES) : next;
    if (this.started) this.flush(false);
  }

  /** Every sound sent is answered by a commit and nothing is grey. */
  private covered = (): boolean => this.open === 0 && !this.view.grey;

  /**
   * Ends the dictation: the rest goes out with `commit: true`, then the socket
   * is closed. It ends at once only when nothing was spoken since the last
   * commit; otherwise it waits for the commits that cover the speech (a late
   * VAD commit for an earlier sentence is not enough), plus a short grace for
   * a late word. If the time runs out first, the text so far comes back with
   * `complete: false`: the caller keeps the recording, nothing is dropped.
   */
  finish(): Promise<ScribeEnd> {
    if (this.ended || this.finishing) return Promise.resolve({ text: this.text(), complete: !this.lost && this.covered() });
    if (!this.started) {
      const complete = this.samples16k === 0;
      this.end();
      return Promise.resolve({ text: this.text(), complete });
    }
    return new Promise((resolve) => {
      this.finishing = (end) => {
        this.finishing = null;
        this.end();
        resolve(end);
      };
      this.flush(true);
      if (this.covered()) return this.finishing({ text: this.text(), complete: true });
      this.timers.push(setTimeout(() => this.finishing?.({ text: this.text(), complete: this.covered() }), this.o.finishTimeoutMs ?? 4000));
    });
  }

  /** Drops the connection now; nothing arrives after this. */
  close(): void {
    this.listeners.clear();
    this.lostListeners.clear();
    this.view = { firm: "", grey: "" };
    this.finishing?.({ text: "", complete: false });
    this.end();
  }

  private end(): void {
    if (this.ended) return;
    this.ended = true;
    this.timers.forEach(clearTimeout);
    this.timers = [];
    if (this.grace) clearTimeout(this.grace);
    this.grace = null;
    this.pending = new Float32Array(0);
    this.sock.onmessage = null;
    this.sock.onclose = null;
    try {
      this.sock.close(1000);
    } catch {
      // already gone
    }
  }

  private lose(reason: LostReason): void {
    if (this.ended) return;
    if (this.finishing) return this.finishing({ text: this.text(), complete: false, lost: reason });
    this.lost = reason;
    const cbs = [...this.lostListeners];
    this.end();
    cbs.forEach((cb) => cb(reason));
  }

  /** Counts the segments the server's VAD will cut from what is sent. */
  private track(samples: Float32Array): void {
    let sum = 0;
    for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
    if (samples.length && Math.sqrt(sum / samples.length) > LOUD_RMS) {
      this.quietRun = 0;
      if (!this.inSegment) {
        this.inSegment = true;
        this.open++;
      }
    } else {
      this.quietRun += samples.length;
      if (this.quietRun >= VAD_SILENCE_S * LIVE_RATE) this.inSegment = false;
    }
  }

  private send(samples: Float32Array, commit: boolean): void {
    if (this.sock.readyState !== 1) return;
    this.track(samples);
    this.sock.send(JSON.stringify({ message_type: "input_audio_chunk", audio_base_64: pcm16Base64(samples), commit, sample_rate: LIVE_RATE }));
  }

  private flush(final: boolean): void {
    let at = 0;
    while (this.pending.length - at >= CHUNK_SAMPLES) {
      this.send(this.pending.subarray(at, at + CHUNK_SAMPLES), false);
      at += CHUNK_SAMPLES;
    }
    const rest = this.pending.slice(at);
    this.pending = final ? new Float32Array(0) : rest;
    // The last message carries the commit; with nothing left it is a short quiet.
    if (final) this.send(rest.length ? rest : new Float32Array(LIVE_RATE / 100), true);
  }

  private set(next: ScribeView): void {
    if (next.firm === this.view.firm && next.grey === this.view.grey) return;
    this.view = next;
    this.listeners.forEach((cb) => cb());
  }

  private message(data: unknown): void {
    let m: { message_type?: unknown; text?: unknown };
    try {
      m = JSON.parse(String(data));
    } catch {
      return;
    }
    const type = typeof m.message_type === "string" ? m.message_type : "";
    const text = typeof m.text === "string" ? m.text.trim() : "";
    if (type === "session_started") {
      this.started = true;
      this.flush(false);
    } else if (type === "partial_transcript") {
      if (text === this.view.grey) return;
      if (text) this.lastWordsAt = this.o.now();
      this.set({ firm: this.view.firm, grey: text });
    } else if (type === "committed_transcript") {
      this.open = Math.max(0, this.open - 1);
      // All committed: speech from now on is a new segment on the server too
      // (this also follows its automatic commit during long speech).
      if (this.open === 0) this.inSegment = false;
      if (text) this.lastWordsAt = this.o.now();
      this.set({ firm: join(this.view.firm, text), grey: "" });
      if (this.finishing && this.covered()) {
        if (this.grace) clearTimeout(this.grace);
        this.grace = setTimeout(() => {
          this.grace = null;
          if (this.covered()) this.finishing?.({ text: this.text(), complete: true });
        }, FINISH_GRACE_MS);
      }
    } else if (ERRORS[type]) {
      this.lose(ERRORS[type]);
    }
  }
}
