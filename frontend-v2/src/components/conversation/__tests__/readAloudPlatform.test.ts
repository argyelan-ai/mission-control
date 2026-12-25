/** What reading aloud asks of the browser: the request it sends and the sound element it drives. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const callBlob = vi.hoisted(() => vi.fn());
vi.mock("@/lib/chatCore/transport", () => ({ callBlob }));
const { browserSpeech } = await import("../readAloudPlatform");

class FakeAudio {
  static all: FakeAudio[] = [];
  src = "";
  preload = "";
  paused = true;
  ended = false;
  currentTime = 0;
  duration = NaN;
  onended: (() => void) | null = null;
  onpause: (() => void) | null = null;
  onerror: (() => void) | null = null;
  plays: string[] = [];
  playResult: Promise<void> = Promise.resolve();
  constructor() {
    FakeAudio.all.push(this);
  }
  play() {
    this.plays.push(this.src);
    this.paused = false;
    return this.playResult;
  }
  pause() {
    this.paused = true;
    this.onpause?.();
  }
  removeAttribute() {
    this.src = "";
  }
  load() {}
}
const revoked: string[] = [];

beforeEach(() => {
  FakeAudio.all = [];
  revoked.length = 0;
  callBlob.mockReset();
  vi.stubGlobal("Audio", FakeAudio);
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:sound", revokeObjectURL: (u: string) => revoked.push(u) }));
});
afterEach(() => vi.unstubAllGlobals());

describe("the request", () => {
  it("posts the text and the language, and nothing else", async () => {
    const blob = new Blob(["x"]);
    callBlob.mockResolvedValue(blob);
    const signal = new AbortController().signal;
    expect(await browserSpeech.speak("Hello", { language: "en", signal })).toBe(blob);
    const [path, init, timeout] = callBlob.mock.calls[0];
    expect(path).toBe("/api/v1/chat/speech");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ text: "Hello", language: "en" });
    expect(init.signal).toBe(signal);
    expect(timeout).toBeGreaterThan(60_000);
  });
});

describe("hearing an answer again", () => {
  const signal = new AbortController().signal;
  const say = (text: string, language = "en") => browserSpeech.speak(text, { language, signal });

  it("asks once and plays the same sound the second time", async () => {
    const blob = new Blob(["again"]);
    callBlob.mockResolvedValueOnce(blob);
    expect(await say("again")).toBe(blob);
    expect(await say("again")).toBe(blob);
    expect(callBlob).toHaveBeenCalledTimes(1);
  });

  it("another text or another language is asked for", async () => {
    callBlob.mockImplementation(async () => new Blob(["x"]));
    await say("one");
    await say("two");
    await say("one", "de");
    expect(callBlob).toHaveBeenCalledTimes(3);
  });

  it("a failure is not kept: the next tap asks again", async () => {
    const blob = new Blob(["ok"]);
    callBlob.mockRejectedValueOnce(new Error("service_off")).mockResolvedValueOnce(blob);
    await expect(say("flaky")).rejects.toThrow("service_off");
    expect(await say("flaky")).toBe(blob);
  });

  it("keeps four sounds and lets go of the one unused for longest", async () => {
    callBlob.mockImplementation(async () => new Blob(["x"]));
    for (const t of ["a", "b", "c", "d"]) await say(t);
    await say("a"); // used again: now "b" is the oldest
    await say("e"); // "b" falls out
    expect(callBlob).toHaveBeenCalledTimes(5);
    await say("a");
    expect(callBlob).toHaveBeenCalledTimes(5);
    await say("b");
    expect(callBlob).toHaveBeenCalledTimes(6);
  });
});

describe("the sound element", () => {
  it("starts a sound inside unlock itself: that is what the tap allows", () => {
    browserSpeech.unlock();
    expect(FakeAudio.all).toHaveLength(1);
    expect(FakeAudio.all[0].plays).toHaveLength(1);
    expect(FakeAudio.all[0].plays[0]).toMatch(/^data:audio\/wav/);
  });

  it("plays the real sound in the same element, and ends when it ends", async () => {
    const player = browserSpeech.unlock();
    const done = player.play(new Blob(["x"]));
    const el = FakeAudio.all[0];
    expect(el.plays.at(-1)).toBe("blob:sound");
    el.ended = true;
    el.onended?.();
    await expect(done).resolves.toBe("ended");
  });

  it("an outside pause (a call, a locked screen) is 'interrupted', not a failure", async () => {
    const player = browserSpeech.unlock();
    const done = player.play(new Blob(["x"]));
    FakeAudio.all[0].onpause?.();
    await expect(done).resolves.toBe("interrupted");
  });

  it("stop ends it as interrupted and makes no failure out of its own pause", async () => {
    const player = browserSpeech.unlock();
    const done = player.play(new Blob(["x"]));
    player.stop();
    await expect(done).resolves.toBe("interrupted");
  });

  it("a sound that cannot play rejects", async () => {
    const player = browserSpeech.unlock();
    FakeAudio.all[0].playResult = Promise.reject(new Error("NotAllowedError"));
    await expect(player.play(new Blob(["x"]))).rejects.toThrow("NotAllowedError");
  });

  it("a broken file rejects", async () => {
    const player = browserSpeech.unlock();
    const done = player.play(new Blob(["x"]));
    FakeAudio.all[0].onerror?.();
    await expect(done).rejects.toThrow("playback_failed");
  });

  it("release lets go of the sound's address, twice is fine", () => {
    const player = browserSpeech.unlock();
    void player.play(new Blob(["x"]));
    player.release();
    player.release();
    expect(revoked).toEqual(["blob:sound"]);
  });

  it("tells time and ignores a length that is not known yet", () => {
    const player = browserSpeech.unlock();
    const el = FakeAudio.all[0];
    el.currentTime = 3;
    expect(player.time()).toEqual({ current: 3, duration: 0 });
    el.duration = 31;
    expect(player.time()).toEqual({ current: 3, duration: 31 });
  });
});
