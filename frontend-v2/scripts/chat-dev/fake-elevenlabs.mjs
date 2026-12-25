#!/usr/bin/env node
/**
 * A stand-in for ElevenLabs' speech-to-text, for development and pictures. It
 * never calls ElevenLabs and costs nothing.
 *
 *   node scripts/chat-dev/fake-elevenlabs.mjs [--port 8098] [--key <the key the backend must send>] [--delay <ms>]
 *
 * It speaks the parts of the protocol the app uses (sources in
 * src/components/conversation/scribeSession.ts and
 * backend/app/services/dictation/elevenlabs.py):
 *
 * - `POST /v1/single-use-token/realtime_scribe` with header `xi-api-key`
 *   → `{"token": ...}` (each token opens one session);
 * - `POST /v1/speech-to-text` → `{"text": ...}` (a whole recording);
 * - WebSocket `/v1/speech-to-text/realtime?token=…&language_code=…`:
 *   `session_started`, then for `input_audio_chunk` messages a word of a fixed
 *   text per 0.35 s of loud sound as `partial_transcript`, and a
 *   `committed_transcript` after 1.5 s of quiet (like `commit_strategy=vad`)
 *   or when a chunk carries `commit: true`.
 *
 * Trouble on purpose and what it saw: `POST /__fake/drop` cuts every open
 * socket (a lost connection), `POST /__fake/refuse` `{"status": 402}` makes
 * the next token calls fail, `POST /__fake/error` `{"type": "quota_exceeded"}`
 * sends that error on every open socket, `POST /__fake/delay` `{"ms": 800}`
 * (or `--delay`) holds every transcript message that long, in order, like a
 * slow recogniser: a VAD commit for an earlier sentence then arrives after the
 * client's own `commit: true`, and a short word has no partial before Done.
 * `GET /__fake/stats` says how many
 * sockets are open, were opened and were closed, and how many chunks came.
 */
import { createHash } from "node:crypto";
import { createServer } from "node:http";

const arg = (name, fallback) => (process.argv.includes(name) ? process.argv[process.argv.indexOf(name) + 1] : fallback);
const PORT = Number(arg("--port", 8098));
let delayMs = Number(arg("--delay", 0));
const KEY = arg("--key", "fake-key");
const TEXTS = {
  de: "Füg bitte noch ein Diagramm für die ganze Woche hinzu, mit Höchst- und Tiefstwert und einer kurzen Legende darunter.", // lang-de-ok
  en: "Please add a chart for the whole week as well, with the highest and the lowest value and a short legend below it.",
};
const RATE = 16_000;
const WORD_EVERY = RATE * 0.35;
const QUIET_COMMIT = RATE * 1.5;
const LOUD = 0.02;

const tokens = new Map();
const sockets = new Set();
const stats = { opened: 0, closed: 0, chunks: 0, tokens: 0, refused: 0 };
let refuse = 0;
let refuseStatus = 402;
let n = 0;

const json = (res, status, body) => res.writeHead(status, { "content-type": "application/json", "access-control-allow-origin": "*" }).end(JSON.stringify(body));
const read = (req) => new Promise((done) => {
  const parts = [];
  req.on("data", (c) => parts.push(c));
  req.on("end", () => done(Buffer.concat(parts)));
});

const server = createServer(async (req, res) => {
  const url = new URL(req.url, "http://x");
  const body = await read(req);
  if (req.method === "POST" && url.pathname === "/v1/single-use-token/realtime_scribe") {
    if (req.headers["xi-api-key"] !== KEY) return json(res, 401, { detail: { type: "authentication_error", code: "invalid_api_key", message: "invalid key" } });
    if (refuse > 0) {
      refuse--;
      stats.refused++;
      return json(res, refuseStatus, { detail: { type: "x", code: "y", message: "refused on purpose" } });
    }
    const token = `sutkn_fake_${++n}`;
    tokens.set(token, { maxSeconds: Number(url.searchParams.get("max_session_duration_seconds")) || null });
    stats.tokens++;
    return json(res, 200, { token });
  }
  if (req.method === "POST" && url.pathname === "/v1/speech-to-text") {
    if (req.headers["xi-api-key"] !== KEY) return json(res, 401, { detail: { type: "authentication_error" } });
    const lang = /name="language_code"\r\n\r\n(\w+)/.exec(body.toString("latin1"))?.[1] ?? "de";
    return json(res, 200, { text: TEXTS[lang] ?? TEXTS.de, language_code: lang });
  }
  if (url.pathname === "/__fake/drop") {
    for (const s of sockets) s.socket.destroy();
    return json(res, 200, { dropped: sockets.size });
  }
  if (url.pathname === "/__fake/refuse") {
    const set = JSON.parse(body.toString() || "{}");
    refuse = set.times ?? 1;
    refuseStatus = set.status ?? 402;
    return json(res, 200, { refuse, refuseStatus });
  }
  if (url.pathname === "/__fake/error") {
    const { type = "quota_exceeded" } = JSON.parse(body.toString() || "{}");
    for (const s of sockets) {
      s.send({ message_type: type, error: "on purpose" });
      s.end();
    }
    return json(res, 200, {});
  }
  if (url.pathname === "/__fake/delay") {
    delayMs = Number(JSON.parse(body.toString() || "{}").ms) || 0;
    return json(res, 200, { delayMs });
  }
  if (url.pathname === "/__fake/stats") return json(res, 200, { open: sockets.size, ...stats });
  if (url.pathname === "/__fake/reset") {
    Object.assign(stats, { opened: 0, closed: 0, chunks: 0, tokens: 0, refused: 0 });
    refuse = 0;
    return json(res, 200, {});
  }
  json(res, 404, {});
});

// ── a small WebSocket server (RFC 6455: text frames, close, ping) ─────────

function frame(op, payload) {
  const len = payload.length;
  const head = len < 126 ? Buffer.from([0x80 | op, len]) : len < 65536 ? Buffer.from([0x80 | op, 126, len >> 8, len & 255]) : Buffer.concat([Buffer.from([0x80 | op, 127]), (() => { const b = Buffer.alloc(8); b.writeBigUInt64BE(BigInt(len)); return b; })()]);
  return Buffer.concat([head, payload]);
}

class Session {
  constructor(socket, lang) {
    Object.assign(this, { socket, words: (TEXTS[lang] ?? TEXTS.de).split(" "), at: 0, segment: [], loud: 0, quiet: 0, heardSpeech: false, buf: Buffer.alloc(0), ended: false });
    sockets.add(this);
    stats.opened++;
    socket.on("data", (d) => this.data(d));
    const gone = () => {
      if (sockets.delete(this)) stats.closed++;
    };
    socket.on("close", gone);
    socket.on("error", gone);
    this.send({ message_type: "session_started", session_id: `fake-${stats.opened}`, config: {} });
  }
  send(m) {
    if (!this.socket.destroyed) this.socket.write(frame(1, Buffer.from(JSON.stringify(m))));
  }
  /** A transcript message, held `delayMs` (timers of equal delay keep the order). */
  say(m) {
    if (delayMs > 0) setTimeout(() => this.send(m), delayMs);
    else this.send(m);
  }
  end() {
    if (this.ended) return;
    this.ended = true;
    if (!this.socket.destroyed) this.socket.end(frame(8, Buffer.from([0x03, 0xe8])));
  }
  data(d) {
    this.buf = Buffer.concat([this.buf, d]);
    for (;;) {
      if (this.buf.length < 2) return;
      const op = this.buf[0] & 15;
      const masked = this.buf[1] & 128;
      let len = this.buf[1] & 127;
      let at = 2;
      if (len === 126) {
        if (this.buf.length < 4) return;
        len = this.buf.readUInt16BE(2);
        at = 4;
      } else if (len === 127) {
        if (this.buf.length < 10) return;
        len = Number(this.buf.readBigUInt64BE(2));
        at = 10;
      }
      const mask = masked ? this.buf.subarray(at, at + 4) : null;
      if (masked) at += 4;
      if (this.buf.length < at + len) return;
      const payload = Buffer.from(this.buf.subarray(at, at + len));
      if (mask) for (let i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];
      this.buf = this.buf.subarray(at + len);
      if (op === 8) return this.end();
      if (op === 9) this.socket.write(frame(10, payload));
      if (op === 1) this.message(payload.toString("utf8"));
    }
  }
  message(text) {
    let m;
    try {
      m = JSON.parse(text);
    } catch {
      return;
    }
    if (m.message_type !== "input_audio_chunk") return;
    stats.chunks++;
    const pcm = Buffer.from(m.audio_base_64 ?? "", "base64");
    let sum = 0;
    for (let i = 0; i + 1 < pcm.length; i += 2) sum += (pcm.readInt16LE(i) / 32768) ** 2;
    const samples = pcm.length / 2;
    const rms = samples ? Math.sqrt(sum / samples) : 0;
    if (rms > LOUD) {
      this.quiet = 0;
      this.loud += samples;
      this.heardSpeech = true;
      while (this.loud >= WORD_EVERY) {
        this.loud -= WORD_EVERY;
        this.segment.push(this.words[this.at++ % this.words.length]);
        this.say({ message_type: "partial_transcript", text: this.segment.join(" ") });
      }
    } else {
      this.quiet += samples;
      if (this.heardSpeech && this.quiet >= QUIET_COMMIT) this.commit();
    }
    if (m.commit) this.commit(true);
  }
  commit(always = false) {
    // Our commit takes a short word too short for a partial of its own.
    if (always && this.loud >= WORD_EVERY * 0.3) {
      this.segment.push(this.words[this.at++ % this.words.length]);
      this.loud = 0;
    }
    if (!this.segment.length && !always) return;
    this.say({ message_type: "committed_transcript", text: this.segment.join(" ") });
    this.segment = [];
    this.heardSpeech = false;
    this.loud = 0;
  }
}

server.on("upgrade", (req, socket) => {
  const url = new URL(req.url, "http://x");
  const token = url.searchParams.get("token");
  if (url.pathname !== "/v1/speech-to-text/realtime" || !tokens.has(token)) {
    socket.end("HTTP/1.1 401 Unauthorized\r\n\r\n");
    return;
  }
  tokens.delete(token); // one use
  const accept = createHash("sha1").update(`${req.headers["sec-websocket-key"]}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest("base64");
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  new Session(socket, url.searchParams.get("language_code") ?? "de");
});

server.listen(PORT, "127.0.0.1", () => console.log(`fake ElevenLabs on http://127.0.0.1:${server.address().port}`));
