/**
 * Live dictation with a cloud recogniser (ElevenLabs) inside the hook, against a
 * fake socket that plays the realtime server: the words show while speaking
 * (grey, then firm), nothing reaches the draft before Done, Discard restores
 * the draft, the connection is closed on every way out (stop, leaving, the app
 * going to the background, a long pause), a lost connection keeps what was
 * recognised and the recording, and nothing ever switches to another
 * recogniser by itself.
 */
import { act, cleanup, renderHook } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Refused } from "@/lib/chatCore/transport";
import type { SocketLike } from "../scribeSession";
import { PAUSE_LIMIT_MS, useDictation, type Mic, type Platform } from "../useDictation";

class FakeSocket implements SocketLike {
  readyState = 0;
  sent: { message_type: string; commit?: boolean }[] = [];
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: unknown }) => void) | null = null;
  onclose: ((e: { code: number }) => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) {}
  send(d: string) {
    this.sent.push(JSON.parse(d));
  }
  close() {
    this.closed = true;
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen?.();
    this.say({ message_type: "session_started", session_id: "s", config: {} });
  }
  say(m: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(m) });
  }
  drop() {
    this.readyState = 3;
    this.onclose?.({ code: 1006 });
  }
}

class PcmMic implements Mic {
  released = 0;
  pcm: ((s: Float32Array, r: number) => void) | null = null;
  ended: (() => void) | null = null;
  start() {}
  stop = async () => new Blob([new Uint8Array(64)], { type: "audio/webm" });
  level = () => 0.3;
  release() {
    this.released += 1;
  }
  onEnded(cb: () => void) {
    this.ended = cb;
  }
  onPcm(cb: (s: Float32Array, r: number) => void) {
    this.pcm = cb;
  }
}

const tone = (ms: number, level = 0.3) => Float32Array.from({ length: (48_000 * ms) / 1000 }, (_, i) => level * Math.sin(i / 8));

function setup(over: Partial<Platform> = {}, start = "", pcm = true) {
  const mics: PcmMic[] = [];
  const sockets: FakeSocket[] = [];
  const hidden: (() => void)[] = [];
  const platform = {
    secure: () => true,
    canRecord: () => true,
    status: vi.fn(async (_s: AbortSignal, provider: string | null) => ({ available: true, maxSeconds: 600, live: true, where: "cloud" as const, provider: provider ?? "local" })),
    liveToken: vi.fn(async () => ({ token: "sutkn_1", url: "wss://fake.test/v1/speech-to-text/realtime", modelId: "scribe_v3_live" })),
    connect: vi.fn((url: string) => {
      const s = new FakeSocket(url);
      sockets.push(s);
      return s;
    }),
    open: vi.fn(async () => {
      const m = new PcmMic();
      if (!pcm) (m as { onPcm?: unknown }).onPcm = undefined;
      mics.push(m);
      return m;
    }),
    transcribe: vi.fn(async () => ({ text: "ganze aufnahme" })),
    cleanup: vi.fn(async (t: string) => ({ text: t, status: "unchanged" as const, reason: null })),
    onHidden: (cb: () => void) => (hidden.push(cb), () => {}),
    now: () => Date.now(),
    ...over,
  } satisfies Platform;
  let caret: number | null = null;
  const puts: string[] = [];
  const left: string[] = [];
  const view = renderHook(
    ({ scope }: { scope: string }) => {
      const [text, setText] = useState(start);
      const dict = useDictation({ scope, text, put: (t) => (puts.push(t), setText(t)), caret: () => caret, platform, language: "de", smooth: false, provider: "elevenlabs", onLeave: (t) => void left.push(`${scope}:${t}`) });
      return { dict, text, type: setText };
    },
    { initialProps: { scope: "a" } },
  );
  const sock = () => sockets[sockets.length - 1];
  return { ...view, platform, mics, sockets, sock, hidden, puts, left, setCaret: (c: number | null) => void (caret = c) };
}
type Rig = ReturnType<typeof setup>;
const flush = () => act(() => vi.advanceTimersByTimeAsync(0));
const tap = async (r: Rig) => {
  act(() => r.result.current.dict.tap());
  await flush();
};
/** Taps, the socket opens, some sound flows. */
const start = async (r: Rig) => {
  await tap(r);
  expect(r.result.current.dict.state.kind).toBe("recording");
  act(() => r.sock().open());
  await say(r, 300);
};
/** `level` 0: the room is quiet (a pause). */
const say = async (r: Rig, ms: number, level = 0.3) => {
  for (let t = 0; t < ms; t += 100) {
    act(() => r.mics[0].pcm?.(tone(100, level), 48_000));
    await act(() => vi.advanceTimersByTimeAsync(100));
  }
};
const server = (r: Rig, m: Record<string, unknown>) => act(() => r.sock().say(m));
const live = (r: Rig) => r.result.current.dict.liveText.get();
const done = async (r: Rig) => {
  act(() => r.result.current.dict.done());
  await flush();
};

beforeEach(() => vi.useFakeTimers({ now: 1_000_000 }));
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("live text while speaking", () => {
  it("asks the chosen recogniser for status and token, and connects in the chosen language", async () => {
    const r = setup();
    await tap(r);
    expect(r.platform.status).toHaveBeenCalledWith(expect.anything(), "elevenlabs");
    expect(r.platform.liveToken).toHaveBeenCalledWith("elevenlabs", expect.anything());
    const u = new URL(r.sock().url);
    expect(u.searchParams.get("token")).toBe("sutkn_1");
    expect(u.searchParams.get("language_code")).toBe("de");
    expect(r.result.current.dict.state).toMatchObject({ kind: "recording", where: "cloud", provider: "elevenlabs" });
  });

  it("grey while uncertain, firm when committed, at the caret — and the draft is untouched", async () => {
    const r = setup({}, "Bitte prüf den Test"); // lang-de-ok
    r.setCaret(5);
    await start(r);
    expect(live(r)).toEqual({ before: "Bitte", firm: "", grey: "", after: " prüf den Test" }); // lang-de-ok
    server(r, { message_type: "partial_transcript", text: "noch ein" });
    expect(live(r)).toMatchObject({ firm: "", grey: "noch ein" });
    server(r, { message_type: "committed_transcript", text: "noch ein Diagramm," });
    server(r, { message_type: "partial_transcript", text: "mit Höchstwert" }); // lang-de-ok
    const v = live(r)!;
    // What the field shows is the four parts one after the other.
    expect(v).toEqual({ before: "Bitte ", firm: "noch ein Diagramm,", grey: " mit Höchstwert", after: " prüf den Test" }); // lang-de-ok
    expect(r.puts).toEqual([]);
    expect(r.result.current.text).toBe("Bitte prüf den Test"); // lang-de-ok
    expect(r.sock().sent.some((m) => m.message_type === "input_audio_chunk")).toBe(true);
  });

  it("Done commits, writes the words where the caret was, closes the connection and asks for nothing else", async () => {
    const r = setup({}, "Anfang Ende");
    r.setCaret(7);
    await start(r);
    server(r, { message_type: "partial_transcript", text: "Mitte" });
    r.setCaret(0);
    await done(r);
    expect(r.sock().sent.at(-1)).toMatchObject({ commit: true });
    server(r, { message_type: "committed_transcript", text: "Mitte" });
    await act(() => vi.advanceTimersByTimeAsync(500));
    expect(r.result.current.text).toBe("Anfang Mitte Ende");
    expect(r.result.current.dict.state.kind).toBe("idle");
    expect(r.sock().closed).toBe(true);
    expect(r.mics[0].released).toBe(1);
    expect(r.platform.transcribe).not.toHaveBeenCalled();
    expect(live(r)).toBeNull();
  });

  it("Discard closes the connection and leaves the draft exactly as it was", async () => {
    const r = setup({}, "unverändert"); // lang-de-ok
    await start(r);
    server(r, { message_type: "partial_transcript", text: "weg damit" });
    act(() => r.result.current.dict.discard());
    await act(() => vi.advanceTimersByTimeAsync(5000));
    expect(r.sock().closed).toBe(true);
    expect(r.result.current.text).toBe("unverändert"); // lang-de-ok
    expect(r.puts).toEqual([]);
    expect(live(r)).toBeNull();
    expect(r.mics[0].released).toBe(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("leaving the chat closes the connection; nothing lands afterwards", async () => {
    const r = setup();
    await start(r);
    const s = r.sock();
    r.unmount();
    expect(s.closed).toBe(true);
    act(() => s.say({ message_type: "committed_transcript", text: "zu spät" })); // lang-de-ok
    await act(() => vi.advanceTimersByTimeAsync(5000));
    expect(r.puts).toEqual([]);
    expect(r.mics[0].released).toBe(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("words that were seen are kept for the chat that is left, by leaving and by switching", async () => {
    for (const leave of [(r: Rig) => r.unmount(), (r: Rig) => r.rerender({ scope: "b" })]) {
      const r = setup({}, "Hallo");
      await start(r);
      server(r, { message_type: "committed_transcript", text: "zwei Minuten Text" });
      leave(r);
      expect(r.left).toEqual(["a:Hallo zwei Minuten Text"]);
      expect(r.sock().closed).toBe(true);
      cleanup();
    }
  });

  it("nothing is kept on leaving when no word came, or after Discard", async () => {
    const r = setup({}, "Hallo");
    await start(r);
    r.unmount();
    expect(r.left).toEqual([]);
    const q = setup({}, "Hallo");
    await start(q);
    server(q, { message_type: "committed_transcript", text: "weg" });
    act(() => q.result.current.dict.discard());
    q.unmount();
    expect(q.left).toEqual([]);
  });

  it("switching chats closes the connection", async () => {
    const r = setup();
    await start(r);
    r.rerender({ scope: "b" });
    expect(r.sock().closed).toBe(true);
    expect(r.result.current.dict.state.kind).toBe("idle");
  });
});

describe("billing runs per second: the connection never stays open by itself", () => {
  it("the app going to the background closes it; what was recognised stays and the recording is kept", async () => {
    const r = setup({}, "Hallo");
    await start(r);
    server(r, { message_type: "committed_transcript", text: "bis hierher" });
    act(() => r.hidden[0]());
    await flush();
    expect(r.sock().closed).toBe(true);
    expect(r.mics[0].released).toBe(1);
    expect(r.result.current.text).toBe("Hallo bis hierher");
    expect(r.result.current.dict.state).toMatchObject({ kind: "kept", why: "interrupted" });
  });

  it(`a pause of ${PAUSE_LIMIT_MS / 1000} s without new words ends it like Done`, async () => {
    const r = setup();
    await start(r);
    server(r, { message_type: "committed_transcript", text: "ein Satz" });
    await say(r, PAUSE_LIMIT_MS - 1500, 0);
    expect(r.result.current.dict.state.kind).toBe("recording");
    expect(r.sock().closed).toBe(false);
    await say(r, 2000, 0);
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(r.sock().closed).toBe(true);
    expect(r.mics[0].released).toBe(1);
    expect(r.result.current.text).toBe("ein Satz");
    expect(r.result.current.dict.state.kind).toBe("idle");
    expect(r.result.current.dict.line).toBe("pause");
  });

  it("new words move the pause limit on", async () => {
    const r = setup();
    await start(r);
    for (let i = 0; i < 4; i++) {
      await say(r, PAUSE_LIMIT_MS - 5000);
      server(r, { message_type: "partial_transcript", text: `wort ${i}` });
    }
    expect(r.result.current.dict.state.kind).toBe("recording");
  });
});

describe("a lost connection", () => {
  it("keeps what was recognised in the field and the recording, says so in one line", async () => {
    const r = setup({}, "Start");
    await start(r);
    server(r, { message_type: "committed_transcript", text: "erkannt" });
    server(r, { message_type: "partial_transcript", text: "halb" });
    act(() => r.sock().drop());
    await flush();
    expect(r.result.current.text).toBe("Start erkannt halb");
    expect(r.result.current.dict.state).toMatchObject({ kind: "kept", why: "lost", reason: "connection_lost" });
    expect(r.mics[0].released).toBe(1);
    expect(live(r)).toBeNull();
    expect(r.platform.transcribe).not.toHaveBeenCalled();
  });

  it("Done whose last words are never confirmed: the text is in the field, the recording kept, said in one line", async () => {
    const r = setup({}, "vorher");
    await start(r);
    server(r, { message_type: "committed_transcript", text: "bestätigt" }); // lang-de-ok
    await say(r, 300);
    await done(r);
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(r.result.current.text).toBe("vorher bestätigt"); // lang-de-ok
    expect(r.result.current.dict.state).toMatchObject({ kind: "kept", why: "lost", reason: "unconfirmed" });
    expect(r.sock().closed).toBe(true);
    expect(r.platform.transcribe).not.toHaveBeenCalled();
    act(() => r.result.current.dict.discard());
    expect(r.result.current.text).toBe("vorher");
  });

  it("Keep goes on with the text in the field", async () => {
    const r = setup();
    await start(r);
    server(r, { message_type: "partial_transcript", text: "bleibt" });
    act(() => r.sock().drop());
    await flush();
    act(() => r.result.current.dict.keep());
    expect(r.result.current.dict.state.kind).toBe("idle");
    expect(r.result.current.text).toBe("bleibt");
  });

  it("Discard restores the draft from before the dictation", async () => {
    const r = setup({}, "vorher");
    await start(r);
    server(r, { message_type: "partial_transcript", text: "weg" });
    act(() => r.sock().drop());
    await flush();
    act(() => r.result.current.dict.discard());
    expect(r.result.current.text).toBe("vorher");
    expect(r.result.current.dict.state.kind).toBe("idle");
  });

  it("Recognise again writes the whole recording with the SAME recogniser and replaces the piece", async () => {
    const r = setup({}, "vorher");
    await start(r);
    server(r, { message_type: "partial_transcript", text: "halb" });
    act(() => r.sock().drop());
    await flush();
    act(() => r.result.current.dict.retry());
    await flush();
    expect(r.platform.transcribe).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ provider: "elevenlabs", language: "de" }));
    expect(r.result.current.text).toBe("vorher ganze aufnahme");
    expect(r.result.current.dict.state.kind).toBe("idle");
  });

  it("an error from the recogniser has its own reason (quota used up)", async () => {
    const r = setup();
    await start(r);
    server(r, { message_type: "quota_exceeded", error: "x" });
    await flush();
    expect(r.result.current.dict.state).toMatchObject({ kind: "kept", why: "lost", reason: "quota_used_up" });
    expect(r.sock().closed).toBe(true);
  });
});

describe("no spoken word is lost at the end", () => {
  it("Done waits for the last piece the microphone still holds, then commits", async () => {
    const r = setup();
    await start(r);
    const m = r.mics[0] as PcmMic & { tail?: () => Promise<void> };
    let handed!: () => void;
    m.tail = () => new Promise<void>((ok) => {
      handed = () => {
        m.pcm?.(tone(60), 48_000);
        ok();
      };
    });
    act(() => r.result.current.dict.done());
    act(() => r.result.current.dict.done());
    await flush();
    expect(r.sock().sent.some((x) => x.commit)).toBe(false);
    const before = r.sock().sent.length;
    await act(async () => handed());
    await flush();
    expect(r.sock().sent.filter((x) => x.commit)).toHaveLength(1);
    expect(r.sock().sent.length).toBeGreaterThan(before);
  });

  it("a microphone taken away while Done is running does not throw the words away", async () => {
    const r = setup();
    await start(r);
    server(r, { message_type: "partial_transcript", text: "alles da" });
    let stopped!: (b: Blob) => void;
    r.mics[0].stop = () => new Promise<Blob>((ok) => (stopped = ok));
    act(() => r.result.current.dict.done());
    act(() => r.mics[0].ended?.());
    await act(async () => stopped(new Blob([new Uint8Array(64)])));
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(r.result.current.text).toBe("alles da");
  });

  it("Recognise again takes the place of the live words even when the draft was edited elsewhere", async () => {
    const r = setup({}, "vorher");
    await start(r);
    server(r, { message_type: "partial_transcript", text: "halb" });
    act(() => r.sock().drop());
    await flush();
    expect(r.result.current.text).toBe("vorher halb");
    act(() => r.result.current.type("ganz vorher halb"));
    await flush();
    act(() => r.result.current.dict.retry());
    await flush();
    expect(r.result.current.text).toBe("ganz vorher ganze aufnahme");
  });

  it("Discard still restores the draft after Recognise again failed", async () => {
    const r = setup({ transcribe: vi.fn(async () => { throw new Refused(502, "service_unreachable"); }) }, "vorher");
    await start(r);
    server(r, { message_type: "partial_transcript", text: "halb" });
    act(() => r.sock().drop());
    await flush();
    act(() => r.result.current.dict.retry());
    await flush();
    expect(r.result.current.dict.state.kind).toBe("kept");
    act(() => r.result.current.dict.discard());
    expect(r.result.current.text).toBe("vorher");
  });

  it("the app left while the microphone was still opening: nothing is connected, the microphone is freed", async () => {
    const r = setup({ hidden: () => true });
    await tap(r);
    expect(r.sockets).toHaveLength(0);
    expect(r.mics[0].released).toBeGreaterThan(0);
    expect(r.result.current.dict.state.kind).toBe("idle");
  });
});

describe("never a silent switch", () => {
  it.each([
    ["key_missing", "keyMissing"],
    ["key_refused", "keyRefused"],
    ["quota_used_up", "quota"],
    ["service_unreachable", "unreachable"],
    ["service_busy", "busy"],
    ["too_many", "busy"],
  ])("a token refused for %s says so, frees the microphone and transcribes nothing", async (reason, line) => {
    const r = setup({ liveToken: vi.fn(async () => Promise.reject(new Refused(503, reason))) });
    await tap(r);
    expect(r.result.current.dict.state.kind).toBe("idle");
    expect(r.result.current.dict.line).toBe(line);
    expect(r.sockets).toEqual([]);
    expect(r.mics.every((m) => m.released === 1)).toBe(true);
    expect(r.platform.transcribe).not.toHaveBeenCalled();
    expect(r.platform.status).toHaveBeenCalledTimes(1);
    expect(r.platform.status).toHaveBeenCalledWith(expect.anything(), "elevenlabs");
  });

  it("a recogniser without a key is off before the microphone opens", async () => {
    const r = setup({ status: vi.fn(async () => ({ available: false, maxSeconds: 600, live: true, where: "cloud" as const, provider: "elevenlabs", reason: "key_missing" })) });
    await tap(r);
    expect(r.result.current.dict.line).toBe("keyMissing");
    expect(r.platform.open).not.toHaveBeenCalled();
    expect(r.platform.liveToken).not.toHaveBeenCalled();
  });

  it("a browser without the sound as numbers records and writes with the same recogniser", async () => {
    const r = setup({}, "", false);
    await tap(r);
    expect(r.sockets).toEqual([]);
    expect(live(r)).toBeNull();
    await done(r);
    expect(r.platform.transcribe).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ provider: "elevenlabs" }));
  });

  it("sound that never arrived (a suspended audio context) is written whole by the same recogniser", async () => {
    const r = setup();
    await tap(r);
    act(() => r.sock().open());
    await act(() => vi.advanceTimersByTimeAsync(4000));
    await done(r);
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(r.platform.transcribe).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ provider: "elevenlabs" }));
    expect(r.result.current.text).toBe("ganze aufnahme");
  });

  it("a late commit after Discard lands nowhere", async () => {
    const r = setup();
    await start(r);
    server(r, { message_type: "partial_transcript", text: "x" });
    act(() => r.result.current.dict.done());
    await flush();
    expect(r.result.current.dict.state.kind).toBe("writing");
    const s = r.sock();
    act(() => r.result.current.dict.discard());
    act(() => s.say({ message_type: "committed_transcript", text: "spät" })); // lang-de-ok
    await act(() => vi.advanceTimersByTimeAsync(5000));
    expect(r.puts).toEqual([]);
    expect(s.closed).toBe(true);
  });
});
