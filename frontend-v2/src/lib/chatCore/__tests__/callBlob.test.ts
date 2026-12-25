/** `callBlob`: an answer that is a file (audio) comes back as bytes; a "no" is told apart as `call` does it. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { Refused, Unreachable, callBlob } from "../transport";

afterEach(() => vi.unstubAllGlobals());
const answer = (init: ResponseInit, body: BodyInit | null) => vi.stubGlobal("fetch", vi.fn(async () => new Response(body, init)));

describe("callBlob", () => {
  it("gives the bytes and says who is asking", async () => {
    answer({ status: 200, headers: { "content-type": "audio/wav" } }, new Uint8Array([1, 2, 3]));
    const blob = await callBlob("/api/v1/chat/speech", { method: "POST", body: "{}" });
    expect(blob.size).toBe(3);
    expect(blob.type).toBe("audio/wav");
    const [, init] = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(init.headers.Authorization).toMatch(/^Bearer /);
    expect(init.headers["Content-Type"]).toBe("application/json");
    expect(init.cache).toBe("no-store");
  });

  it("a refusal carries its reason", async () => {
    answer({ status: 413 }, JSON.stringify({ detail: { reason: "too_long" } }));
    await expect(callBlob("/x")).rejects.toMatchObject({ constructor: Refused, status: 413, reason: "too_long" });
  });

  it("a service that is off (503) is 'unreachable' with its reason beside it", async () => {
    answer({ status: 503 }, JSON.stringify({ detail: { reason: "service_off" } }));
    const e = await callBlob("/x").catch((x) => x);
    expect(e).toBeInstanceOf(Unreachable);
    expect(e.said.reason).toBe("service_off");
  });

  it("no answer at all is unreachable", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Promise.reject(new TypeError("network"))));
    await expect(callBlob("/x")).rejects.toBeInstanceOf(Unreachable);
  });
});
