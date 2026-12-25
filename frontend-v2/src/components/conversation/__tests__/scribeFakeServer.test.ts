// @vitest-environment node
/**
 * The live session against the fake ElevenLabs (scripts/chat-dev/fake-elevenlabs.mjs)
 * over a real WebSocket, with the fake's delay on: the two orders in which the
 * last words used to get lost on Done.
 *
 * (a) A VAD commit for an EARLIER sentence arrives after Done was tapped, before
 *     the answer to our own commit.
 * (b) One short word after the last commit and Done at once: no partial for it
 *     has come back yet.
 *
 * Nothing here talks to ElevenLabs.
 */
import { type ChildProcess, spawn } from "node:child_process";
import { join } from "node:path";
import { afterAll, beforeAll, expect, it } from "vitest";
import { LIVE_RATE } from "../livePcm";
import { ScribeSession, type SocketLike } from "../scribeSession";

const KEY = "fake-test-credential";
let fake: ChildProcess;
let base = "";

beforeAll(async () => {
  fake = spawn(process.execPath, [join(__dirname, "../../../../scripts/chat-dev/fake-elevenlabs.mjs"), "--port", "0", "--key", KEY, "--delay", "700"]);
  base = await new Promise<string>((ok, no) => {
    fake.stdout!.on("data", (d: Buffer) => {
      const m = /http:\/\/127\.0\.0\.1:\d+/.exec(d.toString());
      if (m) ok(m[0]);
    });
    fake.on("exit", () => no(new Error("the fake server ended")));
  });
});
afterAll(() => {
  fake?.kill();
});

const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));
const tone = (ms: number) => Float32Array.from({ length: (LIVE_RATE * ms) / 1000 }, (_, i) => 0.3 * Math.sin(i / 8));
const quiet = (ms: number) => new Float32Array((LIVE_RATE * ms) / 1000);

/** A session on the fake, with a log of what arrived and when Done was tapped. */
async function session() {
  const r = await fetch(`${base}/v1/single-use-token/realtime_scribe`, { method: "POST", headers: { "xi-api-key": KEY } });
  const { token } = (await r.json()) as { token: string };
  const log: string[] = [];
  const s = new ScribeSession({
    url: `${base.replace("http", "ws")}/v1/speech-to-text/realtime`,
    token,
    modelId: "scribe_v3_live",
    language: "de",
    keyterms: [],
    now: () => Date.now(),
    connect: (u) => {
      const ws = new WebSocket(u);
      ws.addEventListener("message", (e) => {
        const m = JSON.parse(String(e.data)) as { message_type: string; text?: string };
        if (m.message_type !== "session_started") log.push(`${m.message_type}:${m.text ?? ""}`);
      });
      return ws as unknown as SocketLike;
    },
  });
  await wait(300); // the session starts (session_started is not held)
  return { s, log };
}

it("(a) a late VAD commit for the first sentence does not end Done: the tail comes too", async () => {
  const { s, log } = await session();
  s.push(tone(1000), LIVE_RATE);
  s.push(quiet(1600), LIVE_RATE);
  s.push(tone(500), LIVE_RATE);
  const done = s.finish();
  log.push("DONE");
  const end = await done;
  // The order this test is about: the VAD commit for sentence one came after Done.
  const commits = log.map((l, i) => [l, i] as const).filter(([l]) => l.startsWith("committed_transcript"));
  expect(log.indexOf("DONE")).toBe(0);
  expect(commits.length).toBe(2);
  expect(end).toEqual({ text: "Füg bitte noch ein", complete: true }); // lang-de-ok
});

it("(b) one short word after the last commit, Done at once: the word is waited for", async () => {
  const { s, log } = await session();
  s.push(tone(1000), LIVE_RATE);
  s.push(quiet(1600), LIVE_RATE);
  await wait(1000); // the commit for the first sentence has arrived
  expect(log.filter((l) => l.startsWith("committed_transcript"))).toEqual(["committed_transcript:Füg bitte"]); // lang-de-ok
  s.push(tone(200), LIVE_RATE);
  const done = s.finish();
  log.push("DONE");
  const end = await done;
  // No partial for the short word came before Done; its commit came after.
  expect(log.slice(log.indexOf("DONE"))).toEqual(["DONE", "committed_transcript:noch"]);
  expect(end).toEqual({ text: "Füg bitte noch", complete: true }); // lang-de-ok
});
