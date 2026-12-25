import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  SPEECH_PREFS_KEY,
  getSpeechPrefsSnapshot,
  readSpeechPrefs,
  subscribeSpeechPrefs,
  updateSpeechPrefs,
  useSpeechPrefs,
  writeSpeechPrefs,
} from "../speechPrefs";

function memoryStorage(): Storage {
  const m = new Map<string, string>();
  return {
    get length() { return m.size; },
    clear: () => m.clear(),
    getItem: (k: string) => (m.has(k) ? m.get(k)! : null),
    key: (i: number) => Array.from(m.keys())[i] ?? null,
    removeItem: (k: string) => { m.delete(k); },
    setItem: (k: string, v: string) => { m.set(k, String(v)); },
  } as Storage;
}

function throwingStorage(): Storage {
  const boom = () => { throw new Error("SecurityError: storage disabled"); };
  return { length: 0, clear: boom, getItem: boom, key: boom, removeItem: boom, setItem: boom } as unknown as Storage;
}

const DEFAULTS = { language: "auto", smooth: true, recogniser: null } as const;

beforeEach(() => {
  vi.stubGlobal("localStorage", memoryStorage());
  getSpeechPrefsSnapshot();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("speech preferences", () => {
  it("defaults to automatic and smooth on", () => {
    expect(readSpeechPrefs()).toEqual(DEFAULTS);
    expect(getSpeechPrefsSnapshot()).toEqual(DEFAULTS);
    expect(localStorage.getItem(SPEECH_PREFS_KEY)).toBeNull();
  });

  it("falls back for broken or partial stored values", () => {
    localStorage.setItem(SPEECH_PREFS_KEY, "{broken");
    expect(readSpeechPrefs()).toEqual(DEFAULTS);
    localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ language: "fr", smooth: "yes" }));
    expect(readSpeechPrefs()).toEqual(DEFAULTS);
    localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ language: "de" }));
    expect(readSpeechPrefs()).toEqual({ language: "de", smooth: true, recogniser: null });
    localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ language: "en", smooth: false }));
    expect(readSpeechPrefs()).toEqual({ language: "en", smooth: false, recogniser: null });
    localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ recogniser: "elevenlabs" }));
    expect(readSpeechPrefs().recogniser).toBe("elevenlabs");
    for (const bad of [5, "", "Eleven Labs", "../x", "x".repeat(41)]) {
      localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ recogniser: bad }));
      expect(readSpeechPrefs().recogniser).toBeNull();
    }
  });

  it("does not crash when storage is blocked, and still applies in memory", () => {
    vi.stubGlobal("localStorage", throwingStorage());
    expect(readSpeechPrefs()).toEqual(DEFAULTS);
    expect(() => writeSpeechPrefs({ language: "de", smooth: false, recogniser: null })).not.toThrow();
    expect(getSpeechPrefsSnapshot()).toEqual({ language: "de", smooth: false, recogniser: null });
    expect(readSpeechPrefs()).toEqual(DEFAULTS);
  });

  it("keeps the choice when storage can be read but refuses the write", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("QuotaExceededError"); });
    writeSpeechPrefs({ language: "en", smooth: false, recogniser: null });
    expect(getSpeechPrefsSnapshot()).toEqual({ language: "en", smooth: false, recogniser: null });
    vi.restoreAllMocks();
  });

  it("notifies subscribers and keeps a stable snapshot", () => {
    const first = getSpeechPrefsSnapshot();
    expect(getSpeechPrefsSnapshot()).toBe(first);
    const listener = vi.fn();
    const off = subscribeSpeechPrefs(listener);
    writeSpeechPrefs({ language: "de", smooth: false, recogniser: null });
    expect(listener).toHaveBeenCalledTimes(1);
    const next = getSpeechPrefsSnapshot();
    expect(next).toEqual({ language: "de", smooth: false, recogniser: null });
    expect(getSpeechPrefsSnapshot()).toBe(next);
    expect(JSON.parse(localStorage.getItem(SPEECH_PREFS_KEY)!)).toEqual(next);
    off();
    updateSpeechPrefs({ language: "en" });
    expect(listener).toHaveBeenCalledTimes(1);
    expect(getSpeechPrefsSnapshot()).toEqual({ language: "en", smooth: false, recogniser: null });
  });

  it("useSpeechPrefs re-renders on a change", () => {
    const { result } = renderHook(() => useSpeechPrefs());
    expect(result.current).toEqual(DEFAULTS);
    act(() => updateSpeechPrefs({ language: "en", smooth: false }));
    expect(result.current).toEqual({ language: "en", smooth: false, recogniser: null });
  });
});
