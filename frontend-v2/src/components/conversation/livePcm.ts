/**
 * Sound for the live text: whatever sample rate the device gives (44.1 or 48 kHz
 * on an iPhone) becomes 16 kHz mono, and a piece of it becomes 16-bit PCM in
 * base64, the form the realtime recogniser takes. Pure.
 */

export const LIVE_RATE = 16_000;

/** Streaming resampler. Down (44.1/48 kHz): averages the input over each
 *  output step, so a high rate folds down without the whistling that dropping
 *  samples gives. Up (an 8 kHz headset): interpolates between neighbours, so
 *  the sound keeps its speed and pitch. */
export class Resampler {
  private readonly ratio: number;
  private carry: Float32Array = new Float32Array(0);
  /** Where the next output sample starts, counted from the start of `carry`. */
  private pos = 0;

  constructor(from: number, to = LIVE_RATE) {
    if (!(from > 0 && to > 0)) throw new RangeError("a sample rate must be above 0");
    this.ratio = from / to;
  }

  push(input: Float32Array): Float32Array {
    const buf = new Float32Array(this.carry.length + input.length);
    buf.set(this.carry);
    buf.set(input, this.carry.length);
    if (this.ratio < 1) return this.up(buf);
    const out = new Float32Array(Math.floor((buf.length - this.pos) / this.ratio));
    let n = 0;
    let pos = this.pos;
    while (pos + this.ratio <= buf.length && n < out.length) {
      const end = pos + this.ratio;
      let sum = 0;
      for (let i = Math.floor(pos); i < end && i < buf.length; i++) sum += buf[i] * (Math.min(i + 1, end) - Math.max(i, pos));
      out[n++] = sum / this.ratio;
      pos = end;
    }
    const drop = Math.floor(pos);
    this.carry = buf.slice(drop);
    this.pos = pos - drop;
    return out.subarray(0, n);
  }

  /** Each output sample lies between two input samples; the last input
   *  sample waits for its right neighbour in the next piece. */
  private up(buf: Float32Array): Float32Array {
    const out = new Float32Array(Math.max(0, Math.ceil((buf.length - 1 - this.pos) / this.ratio)));
    let n = 0;
    let pos = this.pos;
    while (Math.floor(pos) + 1 < buf.length && n < out.length) {
      const i = Math.floor(pos);
      const f = pos - i;
      out[n++] = buf[i] * (1 - f) + buf[i + 1] * f;
      pos += this.ratio;
    }
    const drop = Math.floor(pos);
    this.carry = buf.slice(drop);
    this.pos = pos - drop;
    return out.subarray(0, n);
  }
}

/** 16-bit little-endian mono PCM, base64 (clipped to the 16-bit range). */
export function pcm16Base64(samples: Float32Array): string {
  const bytes = new Uint8Array(samples.length * 2);
  const v = new DataView(bytes.buffer);
  for (let i = 0; i < samples.length; i++) {
    const x = Math.max(-1, Math.min(1, samples[i]));
    v.setInt16(i * 2, x < 0 ? Math.round(x * 32768) : Math.round(x * 32767), true);
  }
  let text = "";
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(text);
}
