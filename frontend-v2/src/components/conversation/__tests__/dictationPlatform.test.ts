/** What dictation sends to the server and reads back; the pure text rules. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { insertAt, swapPiece } from "../dictationText";

const call = vi.hoisted(() => vi.fn());
vi.mock("@/lib/chatCore/transport", () => ({ call, Refused: class {}, Unreachable: class {} }));
const { browserPlatform, pickType } = await import("../dictationPlatform");

beforeEach(() => call.mockReset());

describe("the calls", () => {
  it("takes the length limit from the server's status, nothing is copied", async () => {
    call.mockResolvedValue({ available: true, provider: "local", max_seconds: 123 });
    const ctl = new AbortController();
    expect(await browserPlatform.status(ctl.signal)).toEqual({ available: true, maxSeconds: 123 });
    expect(call).toHaveBeenCalledWith("/api/v1/chat/dictation/status", { signal: ctl.signal });
    call.mockResolvedValue({ available: false });
    expect(await browserPlatform.status(ctl.signal)).toEqual({ available: false, maxSeconds: null });
  });
  it("posts the recording with its length and language", async () => {
    call.mockResolvedValue({ text: "hallo" });
    const blob = new Blob([new Uint8Array(3)], { type: "audio/mp4" });
    const out = await browserPlatform.transcribe({ blob, durationMs: 7_400.6 }, { language: "de", signal: new AbortController().signal });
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
    await browserPlatform.transcribe({ blob: new Blob(["a"]), durationMs: 5 }, { language: null, signal });
    await browserPlatform.cleanup("hallo", { language: null, signal });
    expect(call.mock.calls[0][0]).toBe("/api/v1/chat/dictation?duration_ms=5");
    expect(JSON.parse(call.mock.calls[1][1].body)).toEqual({ text: "hallo" });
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
