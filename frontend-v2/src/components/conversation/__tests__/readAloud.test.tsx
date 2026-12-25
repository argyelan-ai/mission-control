/**
 * Reading an answer aloud: what the hook does with the sound, the network and
 * the clock. The browser and the server are played by a fake `SpeechPlatform`;
 * what it looks like is checked live in a real browser.
 */
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Refused, Unreachable } from "@/lib/chatCore/transport";
import { FAILED_MS, stopSpeaking, useReadAloud, type Player, type SpeechPlatform } from "../readAloud";
import { useDictation, type Mic, type Platform } from "../useDictation";

const later = <T,>() => {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((a, b) => ((resolve = a), (reject = b)));
  return { promise, resolve, reject };
};

class FakePlayer implements Player {
  played: Blob | null = null;
  stops = 0;
  releases = 0;
  at = { current: 0, duration: 31 };
  end = later<"ended" | "interrupted">();
  play(blob: Blob) {
    this.played = blob;
    return this.end.promise;
  }
  stop() {
    this.stops += 1;
  }
  time = () => this.at;
  release() {
    this.releases += 1;
  }
}

function rig(over: Partial<SpeechPlatform> = {}) {
  const players: FakePlayer[] = [];
  const log: string[] = [];
  const speaks: { text: string; language: string; signal: AbortSignal; out: ReturnType<typeof later<Blob>> }[] = [];
  const platform: SpeechPlatform = {
    unlock: vi.fn(() => {
      log.push("unlock");
      const p = new FakePlayer();
      players.push(p);
      return p;
    }),
    speak: vi.fn((text, o) => {
      log.push("speak");
      const out = later<Blob>();
      speaks.push({ text, language: o.language, signal: o.signal, out });
      return out.promise;
    }),
    ...over,
  };
  return { platform, players, log, speaks };
}
type Rig = ReturnType<typeof rig>;
const mount = (r: Rig, text = "Hello **world**", language = "en") => renderHook(() => useReadAloud({ text, language, platform: r.platform }));
const flush = () => act(() => vi.advanceTimersByTimeAsync(0));
const tap = async (v: ReturnType<typeof mount>) => {
  act(() => v.result.current.tap());
  await flush();
};
const audio = () => new Blob([new Uint8Array(4)], { type: "audio/wav" });
const play = async (v: ReturnType<typeof mount>, r: Rig) => {
  await tap(v);
  await act(async () => r.speaks.at(-1)!.out.resolve(audio()));
  await flush();
};
const kind = (v: ReturnType<typeof mount>) => v.result.current.state.kind;

beforeEach(() => vi.useFakeTimers({ now: 1_000_000 }));
afterEach(() => {
  stopSpeaking();
  cleanup();
  vi.useRealTimers();
});

describe("1 · nothing happens until somebody taps", () => {
  it("asks nothing and makes no sound player while it only stands there", async () => {
    const r = rig();
    const v = mount(r);
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(kind(v)).toBe("idle");
    expect(r.platform.unlock).not.toHaveBeenCalled();
    expect(r.platform.speak).not.toHaveBeenCalled();
  });

  it("the sound is unlocked inside the tap, before the request is even made", () => {
    const r = rig();
    const v = mount(r);
    // No await between the tap and this line: iOS only allows sound that was started by the tap itself.
    act(() => v.result.current.tap());
    expect(r.log).toEqual(["unlock", "speak"]);
    expect(kind(v)).toBe("loading");
  });
});

describe("2 · one answer from the first tap to the end", () => {
  it("loads, plays, and is idle again when it ends; the text goes as it is", async () => {
    const r = rig();
    const v = mount(r, "Hello **world**", "en");
    await tap(v);
    expect(r.speaks[0]).toMatchObject({ text: "Hello **world**", language: "en" });
    const blob = audio();
    await act(async () => r.speaks[0].out.resolve(blob));
    await flush();
    expect(kind(v)).toBe("playing");
    expect(r.players[0].played).toBe(blob);
    await act(async () => r.players[0].end.resolve("ended"));
    await flush();
    expect(kind(v)).toBe("idle");
    expect(r.players[0].releases).toBe(1);
  });

  it("shows how far it is, only while it plays", async () => {
    const r = rig();
    const v = mount(r);
    await play(v, r);
    r.players[0].at = { current: 12.4, duration: 31 };
    await act(() => vi.advanceTimersByTimeAsync(300));
    expect(v.result.current.time).toEqual({ current: 12.4, duration: 31 });
    await act(async () => r.players[0].end.resolve("ended"));
    await flush();
    const asked = vi.fn(r.players[0].time);
    r.players[0].time = asked;
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(asked).not.toHaveBeenCalled();
  });

  it("a tap on a playing answer stops it at once", async () => {
    const r = rig();
    const v = mount(r);
    await play(v, r);
    await tap(v);
    expect(kind(v)).toBe("idle");
    expect(r.players[0].stops).toBe(1);
    expect(r.players[0].releases).toBe(1);
  });

  it("a tap while it still loads cancels the request, and the late audio is never played", async () => {
    const r = rig();
    const v = mount(r);
    await tap(v);
    expect(kind(v)).toBe("loading");
    await tap(v);
    expect(kind(v)).toBe("idle");
    expect(r.speaks[0].signal.aborted).toBe(true);
    await act(async () => r.speaks[0].out.resolve(audio()));
    await flush();
    expect(r.players[0].played).toBeNull();
    expect(kind(v)).toBe("idle");
    expect(r.players[0].releases).toBe(1);
  });

  it("a late answer of a cancelled request never plays in the next one's place", async () => {
    const r = rig();
    const v = mount(r);
    await tap(v);
    await tap(v);
    await tap(v);
    expect(kind(v)).toBe("loading");
    await act(async () => r.speaks[0].out.resolve(audio()));
    await flush();
    expect(kind(v)).toBe("loading");
    expect(r.players[1].played).toBeNull();
    expect(r.players[0].played).toBeNull();
  });

  it("a call or a locked screen that pauses the sound ends it quietly", async () => {
    const r = rig();
    const v = mount(r);
    await play(v, r);
    await act(async () => r.players[0].end.resolve("interrupted"));
    await flush();
    expect(kind(v)).toBe("idle");
  });
});

describe("3 · only one answer plays", () => {
  it("starting a second one stops the first", async () => {
    const r = rig();
    const a = mount(r, "first");
    const b = mount(r, "second");
    await play(a, r);
    await tap(b);
    expect(kind(a)).toBe("idle");
    expect(r.players[0].stops).toBe(1);
    expect(kind(b)).toBe("loading");
    expect(r.speaks[1].text).toBe("second");
  });

  it("starting a second one while the first loads cancels the first request", async () => {
    const r = rig();
    const a = mount(r, "first");
    const b = mount(r, "second");
    await tap(a);
    await tap(b);
    expect(r.speaks[0].signal.aborted).toBe(true);
    expect(kind(a)).toBe("idle");
  });

  it("leaving the chat (the button goes away) stops the sound", async () => {
    const r = rig();
    const v = mount(r);
    await play(v, r);
    v.unmount();
    expect(r.players[0].stops).toBe(1);
    expect(r.players[0].releases).toBe(1);
  });

  it("stopSpeaking (switching chats, starting dictation) stops what plays or loads", async () => {
    const r = rig();
    const v = mount(r);
    await play(v, r);
    act(() => stopSpeaking());
    expect(kind(v)).toBe("idle");
    expect(r.players[0].stops).toBe(1);
    const w = mount(r);
    await tap(w);
    act(() => stopSpeaking());
    expect(kind(w)).toBe("idle");
    expect(r.speaks.at(-1)!.signal.aborted).toBe(true);
  });

  it("stopSpeaking with nothing playing does nothing", () => {
    expect(() => stopSpeaking()).not.toThrow();
  });
});

describe("4 · when it does not work", () => {
  const refuse = (reason: string, status = 503) => new Unreachable(`HTTP ${status}`, {}, { reason });
  const run = async (e: unknown) => {
    const r = rig({ speak: vi.fn(async () => Promise.reject(e)) });
    const v = mount(r);
    await tap(v);
    return { r, v };
  };

  it.each(["service_off", "service_slow", "provider_unknown"])("%s: reading aloud is off, nothing else is tried", async (reason) => {
    const { r, v } = await run(refuse(reason));
    expect(v.result.current.state).toEqual({ kind: "off" });
    expect(r.platform.speak).toHaveBeenCalledTimes(1);
    expect(r.players[0].releases).toBe(1);
  });

  it("too long is its own failure", async () => {
    const { v } = await run(new Refused(413, "too_long"));
    expect(v.result.current.state).toEqual({ kind: "failed", why: "too_long" });
  });

  it.each([
    ["the service could not speak", refuse("speech_failed", 502)],
    ["no answer at all", new Unreachable("TypeError: network")],
    ["a text with nothing to say", new Refused(422, "nothing_to_say")],
  ])("%s: failed", async (_n, e) => {
    const { v } = await run(e);
    expect(v.result.current.state).toEqual({ kind: "failed", why: "failed" });
  });

  it("a sound the browser cannot play is a failure", async () => {
    const r = rig();
    const v = mount(r);
    await tap(v);
    await act(async () => r.speaks[0].out.resolve(audio()));
    await act(async () => r.players[0].end.reject(new Error("NotAllowedError")));
    await flush();
    expect(v.result.current.state).toEqual({ kind: "failed", why: "failed" });
    expect(r.players[0].releases).toBe(1);
  });

  it("a failure fades after a few seconds; off stays until the next tap", async () => {
    const { v } = await run(new Refused(413, "too_long"));
    await act(() => vi.advanceTimersByTimeAsync(FAILED_MS - 10));
    expect(kind(v)).toBe("failed");
    await act(() => vi.advanceTimersByTimeAsync(20));
    expect(kind(v)).toBe("idle");
    const off = await run(refuse("service_off"));
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(kind(off.v)).toBe("off");
  });

  it("a tap after off or failed tries again", async () => {
    let calls = 0;
    const r = rig({
      speak: vi.fn(async () => {
        calls += 1;
        if (calls === 1) throw refuse("service_off");
        return audio();
      }),
    });
    const v = mount(r);
    await tap(v);
    expect(kind(v)).toBe("off");
    await tap(v);
    expect(kind(v)).toBe("playing");
  });

  it("a late failure of a request that was cancelled shows nothing", async () => {
    const r = rig();
    const v = mount(r);
    await tap(v);
    await tap(v);
    await act(async () => r.speaks[0].out.reject(refuse("service_off")));
    await flush();
    expect(kind(v)).toBe("idle");
  });
});

describe("5 · dictation and the speaker", () => {
  function dictSetup(over: Partial<Platform> = {}) {
    let started = false;
    let releases = 0;
    const mic: Mic = {
      start() {
        started = true;
      },
      stop: async () => new Blob([new Uint8Array(2)]),
      level: () => 0,
      release() {
        releases += 1;
      },
      onEnded() {},
    };
    const platform: Platform = {
      secure: () => true,
      canRecord: () => true,
      status: vi.fn(async () => ({ available: true, maxSeconds: 600 })),
      open: vi.fn(async () => mic),
      transcribe: vi.fn(async () => ({ text: "hallo" })),
      cleanup: vi.fn(async (t: string) => ({ text: t, status: "unchanged" as const, reason: null })),
      onHidden: () => () => {},
      now: () => Date.now(),
      ...over,
    };
    const view = renderHook(() => useDictation({ scope: "a", text: "", put: () => {}, caret: () => null, platform, language: "en", smooth: false }));
    return { view, platform, started: () => started, releases: () => releases };
  }

  it("does not start speaking while the microphone is still asked for or records", async () => {
    const pending = later<{ available: boolean; maxSeconds: number }>();
    const d = dictSetup({ status: vi.fn(() => pending.promise) });
    act(() => d.view.result.current.tap());
    expect(d.view.result.current.state.kind).toBe("checking");
    const r = rig();
    const sp = mount(r);
    await tap(sp);
    expect(r.platform.unlock).not.toHaveBeenCalled();
    expect(r.platform.speak).not.toHaveBeenCalled();
    expect(kind(sp)).toBe("idle");

    await act(async () => pending.resolve({ available: true, maxSeconds: 600 }));
    await flush();
    expect(d.view.result.current.state.kind).toBe("recording");
    await tap(sp);
    expect(r.platform.unlock).not.toHaveBeenCalled();
    expect(r.platform.speak).not.toHaveBeenCalled();
    expect(d.view.result.current.state.kind).toBe("recording");
    expect(d.started()).toBe(true);

    act(() => d.view.result.current.discard());
    await tap(sp);
    expect(r.platform.unlock).toHaveBeenCalledTimes(1);
    expect(kind(sp)).toBe("loading");
  });

  it("releases the speaker when dictation is done, fails or unmounts", async () => {
    const doneDict = dictSetup();
    act(() => doneDict.view.result.current.tap());
    await flush();
    expect(doneDict.view.result.current.state.kind).toBe("recording");
    const a = rig();
    const sa = mount(a);
    await tap(sa);
    expect(a.platform.speak).not.toHaveBeenCalled();
    act(() => doneDict.view.result.current.done());
    await flush();
    await flush();
    expect(doneDict.view.result.current.state.kind).toBe("idle");
    await tap(sa);
    expect(a.platform.speak).toHaveBeenCalledTimes(1);
    act(() => sa.result.current.tap());
    await flush();

    const errorDict = dictSetup({ status: vi.fn(async () => ({ available: false, maxSeconds: 600, reason: "key_missing" })) });
    act(() => errorDict.view.result.current.tap());
    await flush();
    expect(errorDict.view.result.current.state.kind).toBe("idle");
    const b = rig();
    const sb = mount(b);
    await tap(sb);
    expect(b.platform.speak).toHaveBeenCalledTimes(1);

    const unmountDict = dictSetup();
    act(() => unmountDict.view.result.current.tap());
    await flush();
    expect(unmountDict.view.result.current.state.kind).toBe("recording");
    const c = rig();
    const sc = mount(c);
    await tap(sc);
    expect(c.platform.speak).not.toHaveBeenCalled();
    unmountDict.view.unmount();
    await tap(sc);
    expect(c.platform.speak).toHaveBeenCalledTimes(1);
  });
});
