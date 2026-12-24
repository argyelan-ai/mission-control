/** What dictation asks of the real browser and the real server. */
import { call } from "@/lib/chatCore/transport";
import type { Mic, Platform, Recording, Smoothed } from "./useDictation";

const PATH = "/api/v1/chat/dictation";
/** A first call after a pause loads the speech model: it can take a while. */
const TRANSCRIBE_TIMEOUT_MS = 90_000;
/** The server gives the model 4 s (6 s for long texts); this is a bit more. */
const CLEANUP_TIMEOUT_MS = 9_000;
const STOP_TIMEOUT_MS = 2_000;
/** Whichever the browser can make: Chrome and Firefox webm/opus, Safari mp4. */
const TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];

export const pickType = (isSupported: (t: string) => boolean): string | undefined => TYPES.find(isSupported);

async function open(): Promise<Mic> {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  let ctx: AudioContext | null = null;
  let recorder: MediaRecorder | null = null;
  let released = false;
  const chunks: Blob[] = [];
  try {
    const Ctx = window.AudioContext ?? (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    ctx = new Ctx();
    // iOS may hand it out asleep after the questions before it: the meter would stay flat.
    if (ctx.state === "suspended") void ctx.resume().catch(() => {});
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 512;
    ctx.createMediaStreamSource(stream).connect(analyser);
    const type = pickType((t) => MediaRecorder.isTypeSupported(t));
    recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
    const rec = recorder;
    rec.ondataavailable = (e) => e.data.size > 0 && chunks.push(e.data);
    const buffer = new Uint8Array(analyser.fftSize);
    const blob = () => new Blob(chunks, { type: rec.mimeType || type || "audio/webm" });
    let stopped: Promise<Blob> | null = null;
    return {
      start: () => rec.start(500),
      stop: () =>
        (stopped ??= new Promise<Blob>((resolve) => {
          if (rec.state === "inactive") return resolve(blob());
          rec.onstop = () => resolve(blob());
          // A recorder that never says it stopped: what arrived so far counts.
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
        if (rec.state !== "inactive") rec.stop();
        stream.getTracks().forEach((t) => t.stop());
        void ctx?.close().catch(() => {});
      },
      onEnded: (cb) => stream.getAudioTracks().forEach((t) => t.addEventListener("ended", cb)),
    };
  } catch (e) {
    // Never leave the microphone on after a half-built recorder.
    stream.getTracks().forEach((t) => t.stop());
    void ctx?.close().catch(() => {});
    throw e;
  }
}

export const browserPlatform: Platform = {
  secure: () => window.isSecureContext,
  canRecord: () => typeof MediaRecorder !== "undefined" && !!navigator.mediaDevices?.getUserMedia,
  status: async (signal) => {
    const r = await call<{ available?: boolean; max_seconds?: number }>(`${PATH}/status`, { signal });
    return { available: r.available === true, maxSeconds: typeof r.max_seconds === "number" ? r.max_seconds : null };
  },
  open,
  transcribe: async ({ blob, durationMs }: Recording, { language, signal }) => {
    const form = new FormData();
    form.append("file", blob, `dictation.${blob.type.includes("mp4") ? "m4a" : "webm"}`);
    const q = new URLSearchParams({ duration_ms: String(Math.round(durationMs)), ...(language ? { language } : {}) });
    const r = await call<{ text?: string }>(`${PATH}?${q}`, { method: "POST", body: form, signal }, TRANSCRIBE_TIMEOUT_MS);
    return { text: typeof r.text === "string" ? r.text : "" };
  },
  cleanup: (text, { language, signal }) =>
    call<Smoothed>(`${PATH}/cleanup`, { method: "POST", body: JSON.stringify(language ? { text, language } : { text }), signal }, CLEANUP_TIMEOUT_MS),
  onHidden: (cb) => {
    const on = () => document.visibilityState === "hidden" && cb();
    document.addEventListener("visibilitychange", on);
    return () => document.removeEventListener("visibilitychange", on);
  },
  now: () => Date.now(),
};
