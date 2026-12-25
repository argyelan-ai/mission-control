/** What dictation sends to the server and reads back; the pure text rules. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { insertAt, swapPiece } from "../dictationText";

const call = vi.hoisted(() => vi.fn());
vi.mock("@/lib/chatCore/transport", () => ({ call, Refused: class {}, Unreachable: class {} }));
const { browserPlatform, pickType } = await import("../dictationPlatform");

beforeEach(() => call.mockReset());

describe("the calls", () => {
  it("takes the length limit from the server's status, nothing is copied", async () => {
    call.mockResolvedValue({ available: true, provider: "local", max_seconds: 123, live: false, where: "home" });
    const ctl = new AbortController();
    expect(await browserPlatform.status(ctl.signal, null)).toEqual({ available: true, maxSeconds: 123, live: false, where: "home", provider: "local" });
    expect(call).toHaveBeenCalledWith("/api/v1/chat/dictation/status", { signal: ctl.signal });
    call.mockResolvedValue({ available: false });
    expect(await browserPlatform.status(ctl.signal, null)).toEqual({ available: false, maxSeconds: null, live: false, where: "home" });
  });
  it("asks the status of the chosen recogniser and passes its reason on", async () => {
    call.mockResolvedValue({ available: false, provider: "elevenlabs", max_seconds: 600, live: true, where: "cloud", reason: "key_missing" });
    const ctl = new AbortController();
    expect(await browserPlatform.status(ctl.signal, "elevenlabs")).toEqual({ available: false, maxSeconds: 600, live: true, where: "cloud", provider: "elevenlabs", reason: "key_missing" });
    expect(call).toHaveBeenCalledWith("/api/v1/chat/dictation/status?provider=elevenlabs", { signal: ctl.signal });
  });
  it("asks for a single-use token and gives back only what the socket needs", async () => {
    call.mockResolvedValue({ provider: "elevenlabs", token: "sutkn_1", url: "wss://x.test/rt", model_id: "scribe_v3_live", expires_in_s: 900, max_seconds: 600 });
    const ctl = new AbortController();
    expect(await browserPlatform.liveToken!("elevenlabs", ctl.signal)).toEqual({ token: "sutkn_1", url: "wss://x.test/rt", modelId: "scribe_v3_live" });
    const [path, init] = call.mock.calls[0];
    expect(path).toBe("/api/v1/chat/dictation/live-token?provider=elevenlabs");
    expect(init.method).toBe("POST");
  });
  it("a token answer of another shape is refused, not used", async () => {
    call.mockResolvedValue({ token: 5 });
    await expect(browserPlatform.liveToken!("elevenlabs", new AbortController().signal)).rejects.toThrow();
    call.mockResolvedValue({ token: "t", url: "http://plain.test/rt", model_id: "m" });
    await expect(browserPlatform.liveToken!("elevenlabs", new AbortController().signal)).rejects.toThrow();
  });
  it("posts the recording with its length and language", async () => {
    call.mockResolvedValue({ text: "hallo" });
    const blob = new Blob([new Uint8Array(3)], { type: "audio/mp4" });
    const out = await browserPlatform.transcribe({ blob, durationMs: 7_400.6 }, { language: "de", signal: new AbortController().signal, provider: null });
    expect(out.text).toBe("hallo");
    const [path, init] = call.mock.calls[0];
    expect(path).toBe("/api/v1/chat/dictation?duration_ms=7401&language=de");
    expect(init.method).toBe("POST");
    expect((init.body as FormData).get("file")).toBeInstanceOf(Blob);
    expect(((init.body as FormData).get("file") as File).name).toBe("dictation.m4a");
  });
  it("asks the smoothing with the text and the language", async () => {
    call.mockResolvedValue({ text: "x", status: "unchanged", reason: null });
    await browserPlatform.cleanup("hallo", { language: "en", signal: new AbortController().signal });
    expect(call.mock.calls[0][0]).toBe("/api/v1/chat/dictation/cleanup");
    expect(JSON.parse(call.mock.calls[0][1].body)).toEqual({ text: "hallo", language: "en" });
  });
  it("names no language when none is given: the spoken one counts", async () => {
    call.mockResolvedValue({ text: "x", status: "unchanged", reason: null });
    const signal = new AbortController().signal;
    await browserPlatform.transcribe({ blob: new Blob(["a"]), durationMs: 5 }, { language: null, signal, provider: null });
    await browserPlatform.cleanup("hallo", { language: null, signal });
    expect(call.mock.calls[0][0]).toBe("/api/v1/chat/dictation?duration_ms=5");
    expect(JSON.parse(call.mock.calls[1][1].body)).toEqual({ text: "hallo" });
  });
  it("a whole recording goes to the chosen recogniser, named in the call", async () => {
    call.mockResolvedValue({ text: "x" });
    await browserPlatform.transcribe({ blob: new Blob(["a"]), durationMs: 5 }, { language: "de", signal: new AbortController().signal, provider: "elevenlabs" });
    expect(call.mock.calls[0][0]).toBe("/api/v1/chat/dictation?duration_ms=5&language=de&provider=elevenlabs");
  });
  it("picks webm/opus first and mp4 where that is all there is (Safari)", () => {
    expect(pickType(() => true)).toBe("audio/webm;codecs=opus");
    expect(pickType((t) => t === "audio/mp4")).toBe("audio/mp4");
    expect(pickType(() => false)).toBeUndefined();
  });
});

describe("where the words go", () => {
  it("at the caret with one space on each side where it is needed", () => {
    expect(insertAt("ab cd", 3, "X")).toMatchObject({ text: "ab X cd", start: 3, end: 4 });
    expect(insertAt("ab ", 3, "X").text).toBe("ab X");
    expect(insertAt("", null, "X").text).toBe("X");
    expect(insertAt("ab\n", null, "X").text).toBe("ab\nX");
    expect(insertAt("ab", 99, "X").text).toBe("ab X");
    expect(insertAt("ab", -4, "X").text).toBe("X ab");
  });
  it("swaps exactly the piece", () => {
    const p = insertAt("vor nach", 4, "mitte");
    expect(p.text).toBe("vor mitte nach");
    expect(swapPiece(p, "M").text).toBe("vor M nach");
    expect(swapPiece(swapPiece(p, "M"), "mitte").text).toBe(p.text);
  });
});

describe("the recorder", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });
  it("one that never says it stopped does not hold the microphone for ever", async () => {
    vi.useFakeTimers();
    const track = { stop: vi.fn(), addEventListener: vi.fn() };
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [track], getAudioTracks: () => [track] }) } });
    vi.stubGlobal("MediaRecorder", class {
      static isTypeSupported = () => true;
      state = "inactive";
      mimeType = "audio/webm";
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      start() {
        this.state = "recording";
        this.ondataavailable?.({ data: new Blob(["abc"]) });
      }
      stop() {}
    });
    vi.stubGlobal("AudioContext", class {
      state = "running";
      sampleRate = 48_000;
      onstatechange = null;
      createMediaStreamSource = () => ({ connect() {}, disconnect() {} });
      createAnalyser = () => ({ fftSize: 0, getByteTimeDomainData() {} });
      resume = async () => {};
    });
    const mic = await browserPlatform.open();
    mic.start();
    const got = vi.fn();
    void mic.stop().then(got);
    await vi.advanceTimersByTimeAsync(2_500);
    expect(got).toHaveBeenCalledTimes(1);
    expect((got.mock.calls[0][0] as Blob).size).toBe(3);
  });
});
