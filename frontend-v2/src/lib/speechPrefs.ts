/**
 * Per-device speech preferences for dictation (Settings › Speech).
 *
 * The choice lives in localStorage, every access guarded — it throws in
 * private mode / with blocked site data. Missing or broken values fall back to
 * automatic language, smooth dictation on and the server's default recogniser
 * (`recogniser: null`). A recogniser is only ever the one chosen here: nothing
 * picks another one by itself.
 */
import { useSyncExternalStore } from "react";

export type SpeechLanguage = "auto" | "de" | "en";

export interface SpeechPrefs {
  language: SpeechLanguage;
  smooth: boolean;
  /** The recogniser chosen in Settings (a provider name); `null`: the server's default. */
  recogniser: string | null;
}

export const SPEECH_PREFS_KEY = "mc-speech-prefs";

const DEFAULT_PREFS: SpeechPrefs = { language: "auto", smooth: true, recogniser: null };
const NAME = /^[a-z][a-z0-9_-]{0,39}$/;

function normalize(value: unknown): SpeechPrefs {
  if (!value || typeof value !== "object") return DEFAULT_PREFS;
  const raw = value as Record<string, unknown>;
  return {
    language: raw.language === "de" || raw.language === "en" || raw.language === "auto" ? raw.language : "auto",
    smooth: typeof raw.smooth === "boolean" ? raw.smooth : true,
    recogniser: typeof raw.recogniser === "string" && NAME.test(raw.recogniser) ? raw.recogniser : null,
  };
}

function parse(raw: string | null): SpeechPrefs {
  if (!raw) return DEFAULT_PREFS;
  try {
    return normalize(JSON.parse(raw));
  } catch {
    return DEFAULT_PREFS;
  }
}

function readRaw(): { ok: boolean; raw: string | null } {
  try {
    return { ok: true, raw: localStorage.getItem(SPEECH_PREFS_KEY) };
  } catch {
    return { ok: false, raw: null };
  }
}

export function readSpeechPrefs(): SpeechPrefs {
  return parse(readRaw().raw);
}

let snapshot: SpeechPrefs | null = null;
/** What storage held when the snapshot was taken: a refused write keeps the
 *  choice in memory until another tab stores something. */
let snapshotRaw: string | null | undefined = undefined;
const listeners = new Set<() => void>();

/** Stable snapshot for useSyncExternalStore; re-reads when the stored raw changes. */
export function getSpeechPrefsSnapshot(): SpeechPrefs {
  const { ok, raw } = readRaw();
  if (snapshot && (!ok || raw === snapshotRaw)) return snapshot;
  snapshot = parse(raw);
  snapshotRaw = raw;
  return snapshot;
}

/** Persist the choice (best effort) and apply it right away. */
export function writeSpeechPrefs(next: SpeechPrefs): void {
  const clean = normalize(next);
  const json = JSON.stringify(clean);
  try {
    localStorage.setItem(SPEECH_PREFS_KEY, json);
    snapshotRaw = json;
  } catch {
    /* private mode — still apply for this page */
    snapshotRaw = readRaw().raw;
  }
  snapshot = clean;
  listeners.forEach((fn) => fn());
}

export function updateSpeechPrefs(patch: Partial<SpeechPrefs>): void {
  writeSpeechPrefs({ ...getSpeechPrefsSnapshot(), ...patch });
}

export function subscribeSpeechPrefs(fn: () => void): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function useSpeechPrefs(): SpeechPrefs {
  return useSyncExternalStore(subscribeSpeechPrefs, getSpeechPrefsSnapshot, () => DEFAULT_PREFS);
}
