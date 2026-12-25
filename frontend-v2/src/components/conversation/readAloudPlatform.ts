/** What reading aloud asks of the real browser and the real server. */
import { callBlob } from "@/lib/chatCore/transport";
import type { Player, SpeechPlatform } from "./readAloud";

const PATH = "/api/v1/chat/speech";
/** The service gets 60 s to make the sound; this is a bit more. */
const SPEAK_TIMEOUT_MS = 75_000;

/** A silent wav of 50 ms. Playing it inside the tap is what makes the browser
 *  (iOS above all) allow the real sound later, after the awaited request. */
const SILENCE =
  "data:audio/wav;base64,UklGRrQBAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YZABAACAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICA";

function unlock(): Player {
  const el = new Audio();
  el.preload = "auto";
  el.src = SILENCE;
  // The result does not matter: what counts is that the tap started a sound.
  void el.play().catch(() => {});
  let url: string | null = null;
  let stopped = false;
  let finish: ((how: "ended" | "interrupted") => void) | null = null;
  const forget = () => {
    if (url) URL.revokeObjectURL(url);
    url = null;
  };
  return {
    play: (blob) =>
      new Promise((resolve, reject) => {
        if (stopped) return resolve("interrupted");
        forget();
        url = URL.createObjectURL(blob);
        finish = resolve;
        el.onended = () => resolve("ended");
        // A pause nobody asked for: a call came in, the screen was locked.
        el.onpause = () => !el.ended && !stopped && resolve("interrupted");
        el.onerror = () => reject(new Error("playback_failed"));
        el.src = url;
        el.play().catch(reject);
      }),
    stop: () => {
      stopped = true;
      el.onpause = null;
      el.pause();
      finish?.("interrupted");
    },
    time: () => ({ current: el.currentTime || 0, duration: Number.isFinite(el.duration) ? el.duration : 0 }),
    release: () => {
      stopped = true;
      el.onended = el.onpause = el.onerror = null;
      el.pause();
      el.removeAttribute("src");
      el.load();
      forget();
    },
  };
}

export const browserSpeech: SpeechPlatform = {
  unlock,
  speak: (text, { language, signal }) => callBlob(PATH, { method: "POST", body: JSON.stringify({ text, language }), signal }, SPEAK_TIMEOUT_MS),
};
