// Hands the microphone's sound to the page in pieces of about 100 ms, for the
// live text of a dictation. It keeps nothing and sends nothing anywhere else.
class PcmTap extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buffer = new Float32Array(Math.round(sampleRate / 10));
    this.filled = 0;
    this.stopped = false;
    this.port.onmessage = (e) => {
      if (e.data !== "tail") {
        this.stopped = true;
        return;
      }
      // Done: the last words may sit in a piece that is not full yet.
      if (this.filled > 0) this.port.postMessage(this.buffer.slice(0, this.filled));
      this.filled = 0;
      this.port.postMessage("tail");
    };
  }
  process(inputs) {
    if (this.stopped) return false;
    const channel = inputs[0] && inputs[0][0];
    if (!channel) return true;
    let at = 0;
    while (at < channel.length) {
      const n = Math.min(channel.length - at, this.buffer.length - this.filled);
      this.buffer.set(channel.subarray(at, at + n), this.filled);
      this.filled += n;
      at += n;
      if (this.filled === this.buffer.length) {
        // The size is taken before the buffer is handed over: a transferred
        // array has length 0, and a buffer of 0 would spin this loop forever
        // (the audio thread stops, the page freezes).
        const size = this.buffer.length;
        const out = this.buffer;
        this.port.postMessage(out, [out.buffer]);
        this.buffer = new Float32Array(size);
        this.filled = 0;
      }
    }
    return true;
  }
}
registerProcessor("pcm-tap", PcmTap);
