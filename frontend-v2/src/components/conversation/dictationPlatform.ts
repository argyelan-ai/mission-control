/** What dictation asks of the real browser and the real server. */
import { call } from "@/lib/chatCore/transport";
import type { SocketLike } from "./scribeSession";
import type { LiveTicket, Mic, Platform, Recording, Smoothed, Status } from "./useDictation";

const PATH = "/api/v1/chat/dictation";
/** A first call after a pause loads the speech model: it can take a while. */
const TRANSCRIBE_TIMEOUT_MS = 90_000;
/** The server gives the model 4 s (6 s for long texts); this is a bit more. */
const CLEANUP_TIMEOUT_MS = 9_000;
const TOKEN_TIMEOUT_MS = 10_000;
const STOP_TIMEOUT_MS = 2_000;
/** The rest of the last piece comes at once or not at all (a suspended context). */
const TAIL_TIMEOUT_MS = 150;
/** Whichever the browser can make: Chrome and Firefox webm/opus, Safari mp4. */
const TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];

export const pickType = (isSupported: (t: string) => boolean): string | undefined => TYPES.find(isSupported);

export type DictationStatus = Status;

const withProvider = (path: string, provider: string | null) => (provider ? `${path}?${new URLSearchParams({ provider })}` : path);

/** `provider`: the recogniser chosen in Settings (`null`: the server's default). */
export async function fetchDictationStatus(signal?: AbortSignal, provider: string | null = null): Promise<DictationStatus> {
  const r = await call<{ available?: boolean; max_seconds?: number; live?: boolean; where?: string; provider?: string; reason?: string }>(withProvider(`${PATH}/status`, provider), { signal });
  return {
    available: r.available === true,
    maxSeconds: typeof r.max_seconds === "number" ? r.max_seconds : null,
    live: r.live === true,
    where: r.where === "cloud" ? "cloud" : "home",
    ...(typeof r.provider === "string" ? { provider: r.provider } : {}),
    ...(typeof r.reason === "string" ? { reason: r.reason } : {}),
  };
}

export interface Recogniser {
  name: string;
  where: "home" | "cloud";
  live: boolean;
}
/** What Settings offers (no recogniser is asked or paid for). */
export async function fetchRecognisers(signal?: AbortSignal): Promise<{ default: string; providers: Recogniser[] }> {
  const r = await call<{ default?: string; providers?: { name?: unknown; where?: unknown; live?: unknown }[] }>(`${PATH}/providers`, { signal });
  const providers = (Array.isArray(r.providers) ? r.providers : []).flatMap((p) => (typeof p?.name === "string" ? [{ name: p.name, where: p.where === "cloud" ? ("cloud" as const) : ("home" as const), live: p.live === true }] : []));
  return { default: typeof r.default === "string" ? r.default : "local", providers };
}

/** The token travels in the address: only an encrypted socket, or one on this
 *  machine (a development stand-in), is ever opened. */
const secureSocket = (url: string) => /^wss:\/\//.test(url) || /^ws:\/\/(127\.0\.0\.1|localhost)[:/]/.test(url);

/** A single-use token for a live recogniser. */
async function liveToken(provider: string, signal: AbortSignal): Promise<LiveTicket> {
  const r = await call<{ token?: unknown; url?: unknown; model_id?: unknown }>(withProvider(`${PATH}/live-token`, provider), { method: "POST", signal }, TOKEN_TIMEOUT_MS);
  if (typeof r.token !== "string" || !r.token || typeof r.url !== "string" || !secureSocket(r.url) || typeof r.model_id !== "string") throw new Error("token answer of another shape");
  return { token: r.token, url: r.url, modelId: r.model_id };
}

type AudioCtor = typeof AudioContext;
const audioCtor = (): AudioCtor => window.AudioContext ?? (window as unknown as { webkitAudioContext: AudioCtor }).webkitAudioContext;

/** One audio context for the whole page, used again for every dictation. Safari
 *  only lets one run after a tap. It is never closed or suspended: in Chrome 159
 *  closing or suspending a context that has run an audio worklet freezes the whole
 *  page (measured, also with a plain oscillator). The worklet is told to stop and
 *  the graph is cut instead, so an idle context is all that is left. */
let shared: AudioContext | null = null;
const withWorklet = new WeakSet<AudioContext>();
function context(): AudioContext {
  if (!shared || shared.state === "closed") shared = new (audioCtor())();
  return shared;
}

/** Made inside the tap on the microphone: Safari only lets an audio context run
 *  when it was started by a tap, and the question to the server comes first. */
function prime(): void {
  try {
    void context().resume().catch(() => {});
  } catch {
    shared = null;
  }
}

/** Nothing to free: the context stays for the next dictation. */
function unprime(): void {}

async function open(): Promise<Mic> {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  let ctx: AudioContext | null = null;
  let recorder: MediaRecorder | null = null;
  let released = false;
  const chunks: Blob[] = [];
  let pcm: ((samples: Float32Array, rate: number) => void) | null = null;
  let tail: (() => Promise<void>) | null = null;
  let unplug: () => void = () => {};
  try {
    ctx = context();
    if (ctx.state === "suspended") await ctx.resume().catch(() => {});
    const source = ctx.createMediaStreamSource(stream);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 512;
    source.connect(analyser);
    // The sound as numbers, for the live text. Without it the recording still
    // works and is written as a whole when it is done.
    try {
      if (ctx.audioWorklet) {
        if (!withWorklet.has(ctx)) await ctx.audioWorklet.addModule("/pcm-worklet.js");
        withWorklet.add(ctx);
        const node = new AudioWorkletNode(ctx, "pcm-tap", { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1 });
        const rate = ctx.sampleRate;
        let handed: () => void = () => {};
        node.port.onmessage = (e: MessageEvent<Float32Array | "tail">) => (e.data === "tail" ? handed() : pcm?.(e.data, rate));
        // A node nobody listens to is not run by every browser: a sink that goes nowhere keeps it pulled.
        source.connect(node);
        node.connect(ctx.createMediaStreamDestination());
        tail = () =>
          new Promise<void>((resolve) => {
            handed = resolve;
            setTimeout(resolve, TAIL_TIMEOUT_MS);
            node.port.postMessage("tail");
          });
        unplug = () => {
          node.port.onmessage = null;
          node.port.postMessage("stop");
          source.disconnect();
        };
      }
    } catch {
      tail = null;
    }
    const type = pickType((t) => MediaRecorder.isTypeSupported(t));
    recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
    const rec = recorder;
    rec.ondataavailable = (e) => e.data.size > 0 && chunks.push(e.data);
    const buffer = new Uint8Array(analyser.fftSize);
    const blob = () => new Blob(chunks, { type: rec.mimeType || type || "audio/webm" });
    let stopped: Promise<Blob> | null = null;
    // A phone may pause the audio context (a call, the screen): take it back.
    const keepRunning = () => !released && ctx && ctx.state === "suspended" && void ctx.resume().catch(() => {});
    const ended = new Set<() => void>();
    // iOS Safari: a phone call takes the audio session; the context says
    // "interrupted" and no sound comes any more. That ends the recording.
    ctx.onstatechange = () => {
      if (!released && (ctx?.state as string) === "interrupted") return ended.forEach((cb) => cb());
      keepRunning();
    };
    return {
      start: () => rec.start(500),
      stop: () =>
        (stopped ??= new Promise<Blob>((resolve) => {
          if (rec.state === "inactive") return resolve(blob());
          rec.onstop = () => resolve(blob());
          // A recorder that never says so must not hold the microphone.
          setTimeout(() => resolve(blob()), STOP_TIMEOUT_MS);
          rec.stop();
        })),
      level: () => {
        analyser.getByteTimeDomainData(buffer);
        let sum = 0;
        for (const v of buffer) sum += ((v - 128) / 128) ** 2;
        return Math.min(1, Math.sqrt(sum / buffer.length) * 3);
      },
      release: () => {
        if (released) return;
        released = true;
        pcm = null;
        if (rec.state !== "inactive") rec.stop();
        stream.getTracks().forEach((t) => t.stop());
        try {
          unplug();
        } catch {
          // already gone
        }
      },
      onEnded: (cb) => {
        ended.add(cb);
        stream.getAudioTracks().forEach((t) => t.addEventListener("ended", cb));
      },
      ...(tail ? { onPcm: (cb: (samples: Float32Array, rate: number) => void) => void (pcm = cb), tail } : {}),
    };
  } catch (e) {
    // Never leave the microphone on after a half-built recorder.
    stream.getTracks().forEach((t) => t.stop());
    throw e;
  }
}

export const browserPlatform: Platform = {
  secure: () => window.isSecureContext,
  canRecord: () => typeof MediaRecorder !== "undefined" && !!navigator.mediaDevices?.getUserMedia,
  status: (signal, provider) => fetchDictationStatus(signal, provider),
  liveToken,
  connect: (url) => new WebSocket(url) as unknown as SocketLike,
  prime,
  unprime,
  open,
  transcribe: async ({ blob, durationMs }: Recording, { language, signal, provider }) => {
    const form = new FormData();
    form.append("file", blob, `dictation.${blob.type.includes("mp4") ? "m4a" : "webm"}`);
    const q = new URLSearchParams({ duration_ms: String(Math.round(durationMs)), ...(language ? { language } : {}), ...(provider ? { provider } : {}) });
    const r = await call<{ text?: string }>(`${PATH}?${q}`, { method: "POST", body: form, signal }, TRANSCRIBE_TIMEOUT_MS);
    return { text: typeof r.text === "string" ? r.text : "" };
  },
  cleanup: (text, { language, signal }) =>
    call<Smoothed>(`${PATH}/cleanup`, { method: "POST", body: JSON.stringify(language ? { text, language } : { text }), signal }, CLEANUP_TIMEOUT_MS),
  hidden: () => document.visibilityState === "hidden",
  onHidden: (cb) => {
    const on = () => document.visibilityState === "hidden" && cb();
    document.addEventListener("visibilitychange", on);
    return () => document.removeEventListener("visibilitychange", on);
  },
  now: () => Date.now(),
};
