/**
 * Dictation in the message field: what the hook does with the microphone, the
 * words and the clock. Every browser and server answer is played by a fake
 * `Platform`; what looks like a browser is checked live (DESIGN.md).
 */
import { act, cleanup, renderHook } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Refused, Unreachable } from "@/lib/chatCore/transport";
import { HINT_AFTER_MS, TAP_AGAIN_MS, useDictation, type Mic, type Platform, type Smoothed } from "../useDictation";

class FakeMic implements Mic {
  started = false;
  released = 0;
  size = 5;
  ended: (() => void) | null = null;
  start() {
    this.started = true;
  }
  stop = async () => new Blob([new Uint8Array(this.size)], { type: "audio/webm" });
  level = () => 0.5;
  release() {
    this.released += 1;
  }
  onEnded(cb: () => void) {
    this.ended = cb;
  }
}
const later = <T,>() => {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((a, b) => ((resolve = a), (reject = b)));
  return { promise, resolve, reject };
};
const cleaned = (text: string): Smoothed => ({ text, status: "cleaned", reason: null });

function setup(over: Partial<Platform> = {}, start = "", smooth = true) {
  const mics: FakeMic[] = [];
  const hidden: (() => void)[] = [];
  const unhidden = vi.fn();
  const platform = {
    secure: () => true,
    canRecord: () => true,
    status: vi.fn(async () => ({ available: true, maxSeconds: 600 })),
    open: vi.fn(async () => {
      const m = new FakeMic();
      mics.push(m);
      return m;
    }),
    transcribe: vi.fn(async () => ({ text: "hallo welt" })),
    cleanup: vi.fn(async (t: string) => cleaned(t[0].toUpperCase() + t.slice(1) + ".")),
    onHidden: (cb: () => void) => (hidden.push(cb), unhidden),
    now: () => Date.now(),
    ...over,
  } satisfies Platform;
  let caret: number | null = null;
  const puts: string[] = [];
  const view = renderHook(
    ({ scope }: { scope: string }) => {
      const [text, setText] = useState(start);
      const dict = useDictation({ scope, text, put: (t) => (puts.push(t), setText(t)), caret: () => caret, platform, language: "de", smooth });
      return { dict, text, type: setText };
    },
    { initialProps: { scope: "a" } },
  );
  return { ...view, platform, mics, hidden, unhidden, puts, setCaret: (c: number | null) => void (caret = c) };
}
type Rig = ReturnType<typeof setup>;
const flush = () => act(() => vi.advanceTimersByTimeAsync(0));
const tap = async (r: Rig) => {
  act(() => r.result.current.dict.tap());
  await flush();
};
const record = async (r: Rig) => {
  await tap(r);
  expect(r.result.current.dict.state.kind).toBe("recording");
};
const done = async (r: Rig) => {
  act(() => r.result.current.dict.done());
  await flush();
};
const kind = (r: Rig) => r.result.current.dict.state.kind;

beforeEach(() => vi.useFakeTimers({ now: 1_000_000 }));
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("1 · the microphone and everything it holds", () => {
  it("asks the status, then the browser, then records; the meter runs", async () => {
    const r = setup();
    await tap(r);
    expect(r.platform.status).toHaveBeenCalledTimes(1);
    expect(r.platform.open).toHaveBeenCalledTimes(1);
    expect(r.mics[0].started).toBe(true);
    await act(() => vi.advanceTimersByTimeAsync(350));
    expect(r.result.current.dict.meter.get().length).toBeGreaterThanOrEqual(3);
  });
  it("a question that is never answered blocks nothing, and a later tap asks again", async () => {
    const mic = new FakeMic();
    const first = later<Mic>();
    const open = vi.fn().mockReturnValueOnce(first.promise).mockResolvedValueOnce(mic);
    const r = setup({ open });
    await tap(r);
    expect(kind(r)).toBe("checking");
    expect(r.result.current.dict.busy).toBe(false);
    await tap(r); // a double tap starts nothing twice
    expect(open).toHaveBeenCalledTimes(1);
    await act(() => vi.advanceTimersByTimeAsync(TAP_AGAIN_MS));
    await tap(r);
    expect(open).toHaveBeenCalledTimes(2);
    expect(kind(r)).toBe("recording");
    const late = new FakeMic();
    await act(async () => first.resolve(late));
    expect([late.started, late.released, mic.released]).toEqual([false, 1, 0]);
    expect(kind(r)).toBe("recording");
  });
  it("a recorder that does not start gives the microphone back and says so", async () => {
    const mic = new FakeMic();
    mic.start = () => {
      throw new Error("InvalidStateError");
    };
    const r = setup({ open: vi.fn(async () => mic) });
    await tap(r);
    expect([kind(r), r.result.current.dict.line, mic.released]).toEqual(["idle", "nomic", 1]);
  });
  it("releases the microphone, the meter and the page listener after done", async () => {
    const r = setup();
    await record(r);
    await done(r);
    expect(r.mics[0].released).toBe(1);
    expect(r.unhidden).toHaveBeenCalled();
    expect(r.result.current.dict.meter.get()).toEqual([]);
    expect(vi.getTimerCount()).toBe(0);
  });
  it("releases everything after discard", async () => {
    const r = setup();
    await record(r);
    act(() => r.result.current.dict.discard());
    expect(r.mics[0].released).toBe(1);
    expect(kind(r)).toBe("idle");
    expect(vi.getTimerCount()).toBe(0);
  });
  it("releases everything when the chat is left", async () => {
    const r = setup();
    await record(r);
    r.unmount();
    expect(r.mics[0].released).toBe(1);
    expect(vi.getTimerCount()).toBe(0);
  });
  it("releases everything when another chat is opened, and starts clean there", async () => {
    const r = setup();
    await record(r);
    r.rerender({ scope: "b" });
    expect(r.mics[0].released).toBe(1);
    expect(kind(r)).toBe("idle");
  });
  it("a microphone that arrives after the chat was left is released at once", async () => {
    const mic = later<FakeMic>();
    const r = setup({ open: vi.fn(() => mic.promise) });
    await tap(r);
    r.unmount();
    const m = new FakeMic();
    mic.resolve(m);
    await flush();
    expect(m.released).toBe(1);
    expect(m.started).toBe(false);
  });
  it("makes no request, no permission question and no timer while nobody dictates", async () => {
    const r = setup();
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    r.rerender({ scope: "a" });
    expect(r.platform.status).not.toHaveBeenCalled();
    expect(r.platform.open).not.toHaveBeenCalled();
    expect(r.platform.transcribe).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("2 · done writes at the caret and sends nothing", () => {
  it("shows writing, then puts the words at the caret; what was typed stays", async () => {
    const t = later<{ text: string }>();
    const r = setup({ transcribe: vi.fn(() => t.promise) }, "Bitte prüf den Test"); // lang-de-ok
    r.setCaret(5);
    await record(r);
    await done(r);
    expect(kind(r)).toBe("writing");
    t.resolve({ text: "noch einmal" });
    await flush();
    expect(r.result.current.text).toBe("Bitte Noch einmal. prüf den Test"); // lang-de-ok
    expect(kind(r)).toBe("idle");
  });
  it("adds to the end when no caret is known, with one space", async () => {
    const r = setup({}, "Hallo");
    await record(r);
    await done(r);
    expect(r.puts[0]).toBe("Hallo hallo welt");
  });
  it("a second tap and a second done start nothing twice", async () => {
    const r = setup();
    await tap(r);
    await tap(r);
    expect(r.platform.open).toHaveBeenCalledTimes(1);
    act(() => {
      r.result.current.dict.done();
      r.result.current.dict.done();
    });
    await flush();
    expect(r.platform.transcribe).toHaveBeenCalledTimes(1);
    await tap(r);
    expect(r.platform.open).toHaveBeenCalledTimes(2);
  });
  it("is busy from the tap until the words are in, so Enter and Send wait", async () => {
    const t = later<{ text: string }>();
    const r = setup({ transcribe: vi.fn(() => t.promise) });
    expect(r.result.current.dict.busy).toBe(false);
    await record(r);
    expect(r.result.current.dict.busy).toBe(true);
    await done(r);
    expect(r.result.current.dict.busy).toBe(true);
    t.resolve({ text: "x" });
    await flush();
    expect(r.result.current.dict.busy).toBe(false);
  });
  it("sends the length the device measured, never above the server's limit", async () => {
    const r = setup();
    await record(r);
    await act(() => vi.advanceTimersByTimeAsync(7_000));
    await done(r);
    const rec = vi.mocked(r.platform.transcribe).mock.calls[0][0];
    expect(rec.durationMs).toBe(7_000);
  });
});

describe("3 · smoothing", () => {
  it("smooth off: no clean-up request and no line", async () => {
    const r = setup({}, "", false);
    await record(r);
    await done(r);
    expect(r.result.current.text).toBe("hallo welt");
    expect(r.platform.cleanup).not.toHaveBeenCalled();
    expect(r.result.current.dict.line).toBeNull();
    expect(r.result.current.dict.canToggle).toBe(false);
  });
  it("keeps the raw text visible and editable until the smoothed one is there", async () => {
    const c = later<Smoothed>();
    const r = setup({ cleanup: vi.fn(() => c.promise) });
    await record(r);
    await done(r);
    expect(r.result.current.text).toBe("hallo welt");
    c.resolve(cleaned("Hallo Welt."));
    await flush();
    expect(r.result.current.text).toBe("Hallo Welt.");
    expect(r.result.current.dict.line).toBe("smoothed");
  });
  it("replaces exactly the dictated piece, not what was typed around it", async () => {
    const r = setup({}, "Vorher. Nachher.");
    r.setCaret(8);
    await record(r);
    await done(r);
    expect(r.result.current.text).toBe("Vorher. Hallo welt. Nachher.");
  });
  it("drops the smoothed text quietly when the draft changed meanwhile", async () => {
    const c = later<Smoothed>();
    const r = setup({ cleanup: vi.fn(() => c.promise) });
    await record(r);
    await done(r);
    act(() => r.result.current.type((t) => t + "!"));
    c.resolve(cleaned("Hallo Welt."));
    await flush();
    expect(r.result.current.text).toBe("hallo welt!");
    expect(r.result.current.dict.line).toBeNull();
    expect(r.result.current.dict.canToggle).toBe(false);
  });
  it("switches between original and smoothed, and the offer is gone after typing", async () => {
    const r = setup();
    await record(r);
    await done(r);
    act(() => r.result.current.dict.toggle());
    expect(r.result.current.text).toBe("hallo welt");
    expect(r.result.current.dict.line).toBe("original");
    act(() => r.result.current.dict.toggle());
    expect(r.result.current.text).toBe("Hallo welt.");
    act(() => r.result.current.type((t) => t + " x"));
    expect(r.result.current.dict.line).toBeNull();
    act(() => r.result.current.dict.toggle());
    expect(r.result.current.text).toBe("Hallo welt. x");
  });
  it("the offer is gone after sending (the draft is cleared)", async () => {
    const r = setup();
    await record(r);
    await done(r);
    act(() => r.result.current.type(""));
    expect(r.result.current.dict.line).toBeNull();
  });
  it("too slow: raw stays and one line says so; every other reason keeps the raw text without a line", async () => {
    const slow = setup({ cleanup: vi.fn(async () => ({ text: "hallo welt", status: "kept_raw" as const, reason: "too_slow" })) });
    await record(slow);
    await done(slow);
    expect(slow.result.current.text).toBe("hallo welt");
    expect(slow.result.current.dict.line).toBe("slow");
    cleanup();
    for (const reason of ["guard", "disabled", "model_unavailable", "no_answer", "too_long", "language_not_supported"]) {
      const r = setup({ cleanup: vi.fn(async () => ({ text: "hallo welt", status: "kept_raw" as const, reason })) });
      await record(r);
      await done(r);
      expect(r.result.current.text, reason).toBe("hallo welt");
      expect(r.result.current.dict.line, reason).toBeNull();
      cleanup();
    }
  });
  it("a failed or refused smoothing keeps the raw text silently", async () => {
    const r = setup({ cleanup: vi.fn(async () => Promise.reject(new Unreachable("down"))) });
    await record(r);
    await done(r);
    expect(r.result.current.text).toBe("hallo welt");
    expect(r.result.current.dict.line).toBeNull();
    expect(kind(r)).toBe("idle");
  });
});

describe("4 · failure, no service, no permission", () => {
  it("a failed call keeps the recording; try again writes it; discard drops it", async () => {
    const transcribe = vi.fn().mockRejectedValueOnce(new Unreachable("HTTP 502", {}, { reason: "transcription_failed" })).mockResolvedValue({ text: "zweiter versuch" });
    const r = setup({ transcribe });
    await record(r);
    await done(r);
    const s = r.result.current.dict.state;
    expect(s).toMatchObject({ kind: "kept", why: "failed" });
    expect(r.result.current.text).toBe("");
    act(() => r.result.current.dict.retry());
    await flush();
    expect(r.result.current.text.toLowerCase()).toContain("zweiter versuch");
    expect(transcribe.mock.calls[1][0]).toBe(transcribe.mock.calls[0][0]);
    // and discard
    cleanup();
    const q = setup({ transcribe: vi.fn().mockRejectedValue(new Unreachable("no")) });
    await record(q);
    await done(q);
    expect(q.result.current.dict.state).toMatchObject({ kind: "kept", why: "network" });
    act(() => q.result.current.dict.discard());
    expect(kind(q)).toBe("idle");
  });
  it("a recording above the server's limit is kept but cannot be sent again", async () => {
    const r = setup({ transcribe: vi.fn().mockRejectedValue(new Refused(413, "too_long")) });
    await record(r);
    await done(r);
    expect(r.result.current.dict.state).toMatchObject({ kind: "kept", why: "too_long" });
    act(() => r.result.current.dict.retry());
    await flush();
    expect(r.platform.transcribe).toHaveBeenCalledTimes(1);
  });
  it("service off: the line, no recording, no permission question", async () => {
    const r = setup({ status: vi.fn(async () => ({ available: false, maxSeconds: 600 })) });
    await tap(r);
    expect(r.result.current.dict.line).toBe("off");
    expect(r.platform.open).not.toHaveBeenCalled();
    expect(kind(r)).toBe("idle");
  });
  it("status that cannot be reached counts as off, and the next tap asks again", async () => {
    const status = vi.fn().mockRejectedValueOnce(new Unreachable("down")).mockResolvedValue({ available: true, maxSeconds: 600 });
    const r = setup({ status });
    await tap(r);
    expect(r.result.current.dict.line).toBe("off");
    await tap(r);
    expect(kind(r)).toBe("recording");
    expect(r.result.current.dict.line).toBeNull();
  });
  it("denied: how to allow it; a device without microphone: its own sentence", async () => {
    const denied = setup({ open: vi.fn(async () => Promise.reject(Object.assign(new Error("x"), { name: "NotAllowedError" }))) });
    await tap(denied);
    expect(denied.result.current.dict.line).toBe("denied");
    cleanup();
    const none = setup({ open: vi.fn(async () => Promise.reject(Object.assign(new Error("x"), { name: "NotFoundError" }))) });
    await tap(none);
    expect(none.result.current.dict.line).toBe("nomic");
  });
  it("no https and no MediaRecorder each have their own sentence and ask nothing", async () => {
    const insecure = setup({ secure: () => false });
    await tap(insecure);
    expect(insecure.result.current.dict.line).toBe("insecure");
    expect(insecure.platform.status).not.toHaveBeenCalled();
    cleanup();
    const bare = setup({ canRecord: () => false });
    await tap(bare);
    expect(bare.result.current.dict.line).toBe("unsupported");
    expect(bare.platform.status).not.toHaveBeenCalled();
  });
  it("silence: 'nothing heard' and no empty text", async () => {
    const r = setup({ transcribe: vi.fn(async () => ({ text: "  " })) });
    await record(r);
    await done(r);
    expect(r.result.current.dict.line).toBe("silence");
    expect(r.result.current.text).toBe("");
    expect(r.platform.cleanup).not.toHaveBeenCalled();
  });
  it("interrupted (the track ends): keeps what there is and offers to write it", async () => {
    const r = setup();
    await record(r);
    act(() => r.mics[0].ended?.());
    await flush();
    expect(r.result.current.dict.state).toMatchObject({ kind: "kept", why: "interrupted" });
    expect(r.mics[0].released).toBe(1);
    act(() => r.result.current.dict.retry());
    await flush();
    expect(r.result.current.text.toLowerCase()).toContain("hallo welt");
  });
  it("interrupted (the page is hidden by a call) does the same", async () => {
    const r = setup();
    await record(r);
    act(() => r.hidden[0]());
    await flush();
    expect(r.result.current.dict.state).toMatchObject({ kind: "kept", why: "interrupted" });
  });
  it("an interruption with nothing recorded is silence, not an empty offer", async () => {
    const r = setup();
    await record(r);
    r.mics[0].size = 0;
    act(() => r.mics[0].ended?.());
    await flush();
    expect(kind(r)).toBe("idle");
    expect(r.result.current.dict.line).toBe("silence");
  });
  it("hints at 5 minutes and stops and writes at the limit the server named", async () => {
    const r = setup({ status: vi.fn(async () => ({ available: true, maxSeconds: 420 })) });
    await record(r);
    await act(() => vi.advanceTimersByTimeAsync(HINT_AFTER_MS));
    expect(r.result.current.dict.line).toBe("limit");
    expect(r.result.current.dict.limitMinutes).toBe(7);
    await act(() => vi.advanceTimersByTimeAsync(420_000 - HINT_AFTER_MS + 10));
    expect(r.platform.transcribe).toHaveBeenCalledTimes(1);
    expect(vi.mocked(r.platform.transcribe).mock.calls[0][0].durationMs).toBeLessThanOrEqual(420_000);
    expect(r.result.current.text.toLowerCase()).toContain("hallo welt");
  });
  it("a clock a little ahead never makes the length exceed the limit the server refuses at", async () => {
    let calls = 0;
    const r = setup({ status: vi.fn(async () => ({ available: true, maxSeconds: 60 })), now: () => (calls++ < 2 ? 0 : 61_500) });
    await record(r);
    await act(() => vi.advanceTimersByTimeAsync(60_100));
    expect(vi.mocked(r.platform.transcribe).mock.calls[0][0].durationMs).toBe(60_000);
  });
  it("the limit is the server's number, not a copy: another limit stops at another time", async () => {
    const r = setup({ status: vi.fn(async () => ({ available: true, maxSeconds: 60 })) });
    await record(r);
    await act(() => vi.advanceTimersByTimeAsync(59_000));
    expect(kind(r)).toBe("recording");
    await act(() => vi.advanceTimersByTimeAsync(1_100));
    expect(r.platform.transcribe).toHaveBeenCalledTimes(1);
    expect(r.result.current.dict.line).not.toBe("limit");
  });
});

describe("5 · late answers land nowhere", () => {
  it("after discard while writing", async () => {
    const t = later<{ text: string }>();
    const r = setup({ transcribe: vi.fn(() => t.promise) }, "alt");
    await record(r);
    await done(r);
    act(() => r.result.current.dict.discard());
    t.resolve({ text: "spät" }); // lang-de-ok
    await flush();
    expect(r.result.current.text).toBe("alt");
    expect(kind(r)).toBe("idle");
    expect(r.puts).toEqual([]);
  });
  it("after leaving the chat and after a chat switch", async () => {
    for (const leave of [(r: Rig) => r.unmount(), (r: Rig) => r.rerender({ scope: "b" })]) {
      const t = later<{ text: string }>();
      const r = setup({ transcribe: vi.fn(() => t.promise) });
      await record(r);
      await done(r);
      leave(r);
      t.resolve({ text: "spät" }); // lang-de-ok
      await flush();
      expect(r.puts).toEqual([]);
      cleanup();
    }
  });
  it("a smoothed text arriving after a chat switch is not written either", async () => {
    const c = later<Smoothed>();
    const r = setup({ cleanup: vi.fn(() => c.promise) });
    await record(r);
    await done(r);
    r.rerender({ scope: "b" });
    c.resolve(cleaned("Hallo Welt."));
    await flush();
    expect(r.puts).toEqual(["hallo welt"]);
  });
  it("a late failure after discard does not bring a kept recording back", async () => {
    const t = later<{ text: string }>();
    const r = setup({ transcribe: vi.fn(() => t.promise) });
    await record(r);
    await done(r);
    act(() => r.result.current.dict.discard());
    t.reject(new Unreachable("late"));
    await flush();
    expect(kind(r)).toBe("idle");
  });
});
