/**
 * The ElevenLabs realtime session, against a fake socket: what goes out (the
 * URL, the audio messages), what the grey and the firm text become, how it
 * ends, and that the connection is closed on every way out.
 *
 * Message formats are the ones of the AsyncAPI on
 * https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LIVE_RATE, Resampler, pcm16Base64 } from "../livePcm";
import { CHUNK_SAMPLES, ScribeSession, clampKeyterms, scribeUrl, type SocketLike } from "../scribeSession";

class FakeSocket implements SocketLike {
  static all: FakeSocket[] = [];
  readyState = 0;
  sent: Record<string, unknown>[] = [];
  closed: { code?: number } | null = null;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: unknown }) => void) | null = null;
  onclose: ((e: { code: number }) => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) {
    FakeSocket.all.push(this);
  }
  send(data: string) {
    if (this.readyState !== 1) throw new Error("not open");
    this.sent.push(JSON.parse(data));
  }
  close(code?: number) {
    if (this.closed) return;
    this.closed = { code };
    this.readyState = 3;
  }
  // the server side
  open() {
    this.readyState = 1;
    this.onopen?.();
    this.say({ message_type: "session_started", session_id: "s1", config: {} });
  }
  say(m: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(m) });
  }
  drop(code = 1006) {
    this.readyState = 3;
    this.onclose?.({ code });
  }
  audio() {
    return this.sent.filter((m) => m.message_type === "input_audio_chunk");
  }
}

const tone = (ms: number, rate = LIVE_RATE) => Float32Array.from({ length: (rate * ms) / 1000 }, (_, i) => 0.3 * Math.sin(i / 8));
const quiet = (ms: number, rate = LIVE_RATE) => new Float32Array((rate * ms) / 1000);
/** The grace after a commit, before Done trusts that nothing more comes. */
const GRACE = 400;

function make(over: Partial<ConstructorParameters<typeof ScribeSession>[0]> = {}) {
  let t = 0;
  const s = new ScribeSession({
    url: "wss://fake.test/v1/speech-to-text/realtime",
    token: "sutkn_1",
    modelId: "scribe_v3_live",
    language: "de",
    keyterms: [],
    connect: (u) => new FakeSocket(u),
    now: () => t,
    ...over,
  });
  return { s, sock: () => FakeSocket.all[FakeSocket.all.length - 1], tick: (ms: number) => (t += ms) };
}

beforeEach(() => {
  FakeSocket.all = [];
  vi.useFakeTimers();
});
afterEach(() => vi.useRealTimers());

describe("the connection", () => {
  it("connects with the token, the model, 16 kHz PCM, the VAD commit and the language", () => {
    const { sock } = make();
    const u = new URL(sock().url);
    expect(u.origin + u.pathname).toBe("wss://fake.test/v1/speech-to-text/realtime");
    expect(u.searchParams.get("token")).toBe("sutkn_1");
    expect(u.searchParams.get("model_id")).toBe("scribe_v3_live");
    expect(u.searchParams.get("audio_format")).toBe("pcm_16000");
    expect(u.searchParams.get("commit_strategy")).toBe("vad");
    expect(u.searchParams.get("language_code")).toBe("de");
    expect(u.searchParams.getAll("keyterms")).toEqual([]);
  });

  it("automatic language sends no language code; keyterms are repeated, within the documented limits", () => {
    const u = new URL(scribeUrl({ url: "wss://x.test/rt", token: "t", modelId: "m", language: null, keyterms: ["Argyelan", "Healthcheck"] }));
    expect(u.searchParams.has("language_code")).toBe(false);
    expect(u.searchParams.getAll("keyterms")).toEqual(["Argyelan", "Healthcheck"]);
    const many = Array.from({ length: 150 }, (_, i) => `term${i}`);
    expect(clampKeyterms(many)).toHaveLength(100);
    const long = Array.from({ length: 50 }, (_, i) => `${"w".repeat(30)}${i}`);
    expect(clampKeyterms(long).join("").length).toBeLessThanOrEqual(1000);
    expect(clampKeyterms([" a ", "", "a", "b"])).toEqual(["a", "b"]);
  });

  it("holds the sound until the session started, then sends it in 100 ms pieces as base64 PCM", () => {
    const { s, sock } = make();
    s.push(tone(250), LIVE_RATE);
    expect(sock().sent).toEqual([]);
    sock().open();
    const audio = sock().audio();
    expect(audio).toHaveLength(2);
    expect(audio[0]).toEqual({ message_type: "input_audio_chunk", audio_base_64: expect.any(String), commit: false, sample_rate: 16000 });
    expect(atob(audio[0].audio_base_64 as string).length).toBe(CHUNK_SAMPLES * 2);
    s.push(tone(60), LIVE_RATE);
    expect(sock().audio()).toHaveLength(3); // 50 ms were left over, 60 more make a piece
  });

  it("an 8 kHz headset becomes 16 kHz too, at the right speed (not sent as if it were 16 kHz)", () => {
    const { s } = make();
    const second = Float32Array.from({ length: 8000 }, (_, i) => Math.sin((2 * Math.PI * 440 * i) / 8000));
    s.push(second, 8000);
    expect(s.heardMs).toBeGreaterThan(990);
    expect(s.heardMs).toBeLessThanOrEqual(1000);
  });

  it("the resampler brings 8 kHz up to 16 kHz keeping the pitch", () => {
    const r = new Resampler(8000);
    const out = r.push(Float32Array.from({ length: 8000 }, (_, i) => Math.sin((2 * Math.PI * 440 * i) / 8000)));
    expect(out.length).toBeGreaterThanOrEqual(15_990);
    let crossings = 0;
    for (let i = 1; i < out.length; i++) if ((out[i - 1] < 0) !== (out[i] < 0)) crossings++;
    expect(Math.abs(crossings - 880)).toBeLessThanOrEqual(4);
  });

  it("an iPhone's 48 kHz becomes 16 kHz", () => {
    const { s, sock } = make();
    sock().open();
    s.push(tone(1000, 48_000), 48_000);
    const bytes = sock().audio().reduce((n, m) => n + atob(m.audio_base_64 as string).length, 0);
    expect(Math.abs(bytes - 32_000)).toBeLessThanOrEqual(CHUNK_SAMPLES * 2);
  });
});

describe("grey and firm", () => {
  it("a partial is grey and replaced by the next one; a commit makes it firm", () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "partial_transcript", text: "Füg bitte" }); // lang-de-ok
    expect(s.get()).toEqual({ firm: "", grey: "Füg bitte" }); // lang-de-ok
    sock().say({ message_type: "partial_transcript", text: "Füg bitte noch ein Diagramm" }); // lang-de-ok
    expect(s.get().grey).toBe("Füg bitte noch ein Diagramm"); // lang-de-ok
    sock().say({ message_type: "committed_transcript", text: " Füg bitte noch ein Diagramm hinzu," }); // lang-de-ok
    expect(s.get()).toEqual({ firm: "Füg bitte noch ein Diagramm hinzu,", grey: "" }); // lang-de-ok
    sock().say({ message_type: "partial_transcript", text: "mit Höchstwert" }); // lang-de-ok
    expect(s.get()).toEqual({ firm: "Füg bitte noch ein Diagramm hinzu,", grey: "mit Höchstwert" }); // lang-de-ok
  });

  it("an empty commit adds nothing, a keepalive changes nothing", () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "committed_transcript", text: "eins" });
    sock().say({ message_type: "committed_transcript", text: "  " });
    sock().say({ message_type: "partial_transcript", text: "" });
    expect(s.get()).toEqual({ firm: "eins", grey: "" });
  });

  it("knows when words last changed (the pause limit reads it); a repeated partial is no new word", () => {
    const { s, sock, tick } = make();
    sock().open();
    expect(s.lastWordsAt).toBe(0);
    tick(4000);
    sock().say({ message_type: "partial_transcript", text: "hallo" });
    expect(s.lastWordsAt).toBe(4000);
    tick(3000);
    sock().say({ message_type: "partial_transcript", text: "hallo" });
    expect(s.lastWordsAt).toBe(4000);
  });
});

describe("the end", () => {
  it("Done sends the rest with commit, waits for the commit, closes and gives the whole text", async () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "committed_transcript", text: "Erster Satz." });
    s.push(tone(30), LIVE_RATE);
    sock().say({ message_type: "partial_transcript", text: "zweiter" });
    const done = s.finish();
    const last = sock().audio().at(-1)!;
    expect(last.commit).toBe(true);
    expect(sock().closed).toBeNull();
    sock().say({ message_type: "committed_transcript", text: "zweiter Satz." });
    await vi.advanceTimersByTimeAsync(GRACE);
    await expect(done).resolves.toEqual({ text: "Erster Satz. zweiter Satz.", complete: true });
    expect(sock().closed).not.toBeNull();
  });

  it("nothing open: Done does not wait", async () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "committed_transcript", text: "Fertig." });
    await expect(s.finish()).resolves.toEqual({ text: "Fertig.", complete: true });
    expect(sock().closed).not.toBeNull();
  });

  it("no commit in time: what was shown is kept (firm and grey), marked as not confirmed, and the socket is closed", async () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "partial_transcript", text: "halb gesagt" });
    const done = s.finish();
    await vi.advanceTimersByTimeAsync(5000);
    await expect(done).resolves.toEqual({ text: "halb gesagt", complete: false });
    expect(sock().closed).not.toBeNull();
  });

  it("a late VAD commit for an EARLIER sentence does not end Done: the tail spoken since is waited for", async () => {
    const { s, sock } = make();
    sock().open();
    s.push(tone(1000), LIVE_RATE);
    sock().say({ message_type: "partial_transcript", text: "Satz eins" });
    s.push(quiet(1600), LIVE_RATE);
    s.push(tone(500), LIVE_RATE);
    const done = s.finish();
    const seen = vi.fn();
    void done.then(seen);
    // The commit for sentence one, sent by the server's VAD before our commit arrived.
    sock().say({ message_type: "committed_transcript", text: "Satz eins." });
    await vi.advanceTimersByTimeAsync(GRACE + 100);
    expect(seen).not.toHaveBeenCalled();
    expect(sock().closed).toBeNull();
    sock().say({ message_type: "committed_transcript", text: "und der Rest." }); // lang-de-ok
    await vi.advanceTimersByTimeAsync(GRACE);
    expect(seen).toHaveBeenCalledWith({ text: "Satz eins. und der Rest.", complete: true }); // lang-de-ok
    expect(sock().closed).not.toBeNull();
  });

  it("one short word after the last commit, Done at once: it is waited for, not dropped", async () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "committed_transcript", text: "Erster Satz." });
    s.push(tone(250), LIVE_RATE);
    const done = s.finish();
    const seen = vi.fn();
    void done.then(seen);
    await vi.advanceTimersByTimeAsync(0);
    expect(seen).not.toHaveBeenCalled();
    sock().say({ message_type: "committed_transcript", text: "Ja." });
    await vi.advanceTimersByTimeAsync(GRACE);
    expect(seen).toHaveBeenCalledWith({ text: "Erster Satz. Ja.", complete: true });
  });

  it("a word that shows up within the grace after the covering commit is waited for too", async () => {
    const { s, sock } = make();
    sock().open();
    s.push(tone(300), LIVE_RATE);
    const done = s.finish();
    const seen = vi.fn();
    void done.then(seen);
    sock().say({ message_type: "committed_transcript", text: "Eins." });
    await vi.advanceTimersByTimeAsync(100);
    sock().say({ message_type: "partial_transcript", text: "zwei" });
    await vi.advanceTimersByTimeAsync(GRACE + 500);
    expect(seen).not.toHaveBeenCalled();
    sock().say({ message_type: "committed_transcript", text: "zwei." });
    await vi.advanceTimersByTimeAsync(GRACE);
    expect(seen).toHaveBeenCalledWith({ text: "Eins. zwei.", complete: true });
  });

  it("the time runs out while sound is not covered: the text so far, marked as not confirmed", async () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "committed_transcript", text: "Erster Satz." });
    s.push(tone(400), LIVE_RATE);
    const done = s.finish();
    await vi.advanceTimersByTimeAsync(10_000);
    await expect(done).resolves.toEqual({ text: "Erster Satz.", complete: false });
    expect(sock().closed).not.toBeNull();
  });

  it("only quiet after the last commit: Done ends at once", async () => {
    const { s, sock } = make();
    sock().open();
    s.push(tone(1000), LIVE_RATE);
    s.push(quiet(1600), LIVE_RATE);
    sock().say({ message_type: "committed_transcript", text: "Alles." });
    s.push(quiet(500), LIVE_RATE);
    await expect(s.finish()).resolves.toEqual({ text: "Alles.", complete: true });
  });

  it("close() closes at once and no answer arrives after it", () => {
    const { s, sock } = make();
    sock().open();
    const seen = vi.fn();
    s.subscribe(seen);
    s.close();
    expect(sock().closed).not.toBeNull();
    sock().say({ message_type: "partial_transcript", text: "zu spät" }); // lang-de-ok
    expect(seen).not.toHaveBeenCalled();
    expect(s.get()).toEqual({ firm: "", grey: "" });
  });

  it("closing before the socket opened closes it too", () => {
    const { s, sock } = make();
    s.close();
    expect(sock().closed).not.toBeNull();
  });
});

describe("a lost connection", () => {
  it("a drop keeps the words and says so once; nothing more is sent", () => {
    const { s, sock } = make();
    const lost = vi.fn();
    s.onLost(lost);
    sock().open();
    sock().say({ message_type: "committed_transcript", text: "bis hier" });
    sock().say({ message_type: "partial_transcript", text: "und das" }); // lang-de-ok
    sock().drop();
    expect(lost).toHaveBeenCalledTimes(1);
    expect(lost).toHaveBeenCalledWith("connection_lost");
    expect(s.get()).toEqual({ firm: "bis hier", grey: "und das" }); // lang-de-ok
    expect(s.text()).toBe("bis hier und das"); // lang-de-ok
    expect(() => s.push(tone(200), LIVE_RATE)).not.toThrow();
  });

  it.each([
    ["auth_error", "key_refused"],
    ["quota_exceeded", "quota_used_up"],
    ["rate_limited", "service_busy"],
    ["queue_overflow", "service_busy"],
    ["resource_exhausted", "service_busy"],
    ["session_time_limit_exceeded", "time_limit"],
    ["unaccepted_terms", "terms"],
    ["transcriber_error", "service_failed"],
    ["input_error", "service_failed"],
  ])("the error %s becomes the reason %s and the socket is closed", (type, reason) => {
    const { s, sock } = make();
    const lost = vi.fn();
    s.onLost(lost);
    sock().open();
    sock().say({ message_type: type, error: "details that are not shown" });
    expect(lost).toHaveBeenCalledWith(reason);
    expect(sock().closed).not.toBeNull();
    sock().drop();
    expect(lost).toHaveBeenCalledTimes(1);
  });

  it("a drop while Done waits ends Done with what is there", async () => {
    const { s, sock } = make();
    sock().open();
    sock().say({ message_type: "partial_transcript", text: "fast fertig" });
    const done = s.finish();
    sock().drop();
    await expect(done).resolves.toEqual({ text: "fast fertig", complete: false, lost: "connection_lost" });
  });

  it("a socket that never opens is lost after a while", async () => {
    const { s } = make();
    const lost = vi.fn();
    s.onLost(lost);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(lost).toHaveBeenCalledWith("connection_lost");
  });
});

describe("pcm", () => {
  it("16-bit little endian, clipped", () => {
    const b = atob(pcm16Base64(Float32Array.from([0, 0.5, -1, 2])));
    const v = new DataView(Uint8Array.from(b, (c) => c.charCodeAt(0)).buffer);
    expect([v.getInt16(0, true), v.getInt16(2, true), v.getInt16(4, true), v.getInt16(6, true)]).toEqual([0, 16384, -32768, 32767]);
  });
  it("the resampler keeps the length in any chunking", () => {
    const input = Float32Array.from({ length: 96_000 }, (_, i) => Math.sin(i / 50));
    const r = new Resampler(48_000);
    let n = 0;
    for (const [a, b] of [[0, 1234], [1234, 50_000], [50_000, 96_000]]) n += r.push(input.subarray(a, b)).length;
    expect(Math.abs(n - 32_000)).toBeLessThanOrEqual(2);
  });
});
