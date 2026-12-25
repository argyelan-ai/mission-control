/**
 * The microphone tap (public/pcm-worklet.js) run outside a browser: it hands
 * over 100 ms pieces again and again. A version that sized its next buffer
 * from the one it had just transferred (length 0) froze the audio thread after
 * the first piece.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, it } from "vitest";

it("hands over one 100 ms piece after another, each of full length", () => {
  const posted: number[] = [];
  let Proc: new () => { process(i: Float32Array[][]): boolean; port: { postMessage(m: Float32Array, t: ArrayBuffer[]): void; onmessage: unknown } } = class {} as never;
  class Base {
    port = {
      onmessage: null as unknown,
      postMessage: (m: Float32Array, transfer: ArrayBuffer[]) => {
        posted.push(m.length);
        // Like a real transfer: the sender's array is detached afterwards.
        structuredClone(m, { transfer });
      },
    };
  }
  const run = new Function("AudioWorkletProcessor", "registerProcessor", "sampleRate", readFileSync(join(__dirname, "../../../../public/pcm-worklet.js"), "utf8"));
  run(Base, (_name: string, c: typeof Proc) => (Proc = c), 1280);
  const node = new Proc();
  const block = new Float32Array(128).fill(0.1);
  for (let i = 0; i < 5; i++) expect(node.process([[block]])).toBe(true);
  expect(posted).toEqual([128, 128, 128, 128, 128]);
});

it("asked for the tail, it hands over what is left of the last piece and says so", () => {
  const posted: unknown[] = [];
  let Proc: new () => { process(i: Float32Array[][]): boolean; port: { onmessage: ((e: { data: unknown }) => void) | null } } = class {} as never;
  class Base {
    port = { onmessage: null, postMessage: (m: unknown) => void posted.push(m) };
  }
  const run = new Function("AudioWorkletProcessor", "registerProcessor", "sampleRate", readFileSync(join(__dirname, "../../../../public/pcm-worklet.js"), "utf8"));
  run(Base, (_name: string, c: typeof Proc) => (Proc = c), 48_000);
  const node = new Proc();
  node.process([[new Float32Array(128).fill(0.5)]]);
  node.port.onmessage?.({ data: "tail" });
  expect((posted[0] as Float32Array).length).toBe(128);
  expect(posted[1]).toBe("tail");
  // It goes on until it is stopped, and the tail is not handed over twice.
  expect(node.process([[new Float32Array(128)]])).toBe(true);
  node.port.onmessage?.({ data: "stop" });
  expect(node.process([[new Float32Array(128)]])).toBe(false);
  expect(posted).toHaveLength(2);
});
