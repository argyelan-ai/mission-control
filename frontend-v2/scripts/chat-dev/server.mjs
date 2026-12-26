#!/usr/bin/env node
/**
 * A stand-in for the backend of the new chat view, for development and for
 * `check.mjs`. It keeps chats in memory and speaks the read contract of
 * `docs/specs/chat-entries.md` (entries, state document, half-written answer)
 * over real HTTP and SSE, plus the commands of `docs/specs/chat-commands.md`,
 * which no backend has yet.
 *
 *   node scripts/chat-dev/server.mjs [--port 8099] [--texts texts.json]
 *   NEXT_PUBLIC_API_URL=http://127.0.0.1:8099 npm run dev
 *   http://localhost:3001/conversation
 *
 * The browser talks to it directly: Next's development proxy keeps a stream
 * open towards the browser after the server behind it has gone.
 *
 * Dictation with ElevenLabs goes to `scripts/chat-dev/fake-elevenlabs.mjs`
 * (`--eleven http://127.0.0.1:8098`), never to ElevenLabs.
 *
 * Chats: `weather-running`, `weather-done`, `playground` (a made-up agent
 * answers; see `play`), `empty`, `long`, and every recorded conversation as
 * `rec-<name>`. `POST /__dev/<what>` causes trouble on purpose (see `dev`).
 */
import { createServer } from "node:http";
import { readFileSync, readdirSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const arg = (name, fallback) => (process.argv.includes(name) ? process.argv[process.argv.indexOf(name) + 1] : fallback);
const PORT = Number(arg("--port", 8099));
/** The ElevenLabs stand-in (scripts/chat-dev/fake-elevenlabs.mjs) and the key it wants. */
const ELEVEN = arg("--eleven", "http://127.0.0.1:8098");
const ELEVEN_KEY = arg("--eleven-key", "fake-key");
const TEXTS = JSON.parse(readFileSync(arg("--texts", join(HERE, "texts.json")), "utf8"));
const RECORDED = join(HERE, "../../src/lib/chatCore/__fixtures__/recorded");
const PING_MS = 15_000;
const MAX_TEXT = 20_000;
const MAX_PREVIEW = 4_000;
const MAX_FILE = 5 * 1024 * 1024;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
/** Fixed width like the backend, so it sorts as text. */
const stamp = (ms = Date.now()) => new Date(ms).toISOString().replace("Z", "000+00:00");

/** The queue carries a preview only. */
const preview = (text) => (text.length > MAX_PREVIEW ? { text: text.slice(0, MAX_PREVIEW), chars: text.length } : { text });

/** What the program offers as thinking levels in this stand-in. */
const LEVELS = ["off", "low", "medium", "high", "xhigh"];

// ── a chat ────────────────────────────────────────────────────────────────

class Chat {
  constructor(id, title) {
    Object.assign(this, { id, entries: new Map(), nextRev: 1, resetRev: 0, nextSeq: 1, streams: new Set(), live: new Map(), sent: new Map(), files: new Map(), bytes: new Map(), queue: [], turn: null, helpers: [], agentAlive: true, received: [] });
    this.known = { title, harness: "claude", model: { confirmed: "Opus 5.5" }, effort: { confirmed: "high" }, options: [{ id: "thinking", category: "thought_level", value: "high", choices: LEVELS.map((value) => ({ value, name: value })) }], context: { used: 46_000, size: 200_000, usedPct: 23, at: stamp() }, lastStop: null, capabilities: { cancel: "yes", queue: "adapter", attachments: ["image", "file"], messageIds: true, attachmentLimits: { bytes: MAX_FILE, count: 20 } } };
    this.stateRev = 0;
  }

  /** The state document: what works and what waits, from what is there. */
  get state() {
    const turns = [...this.entries.values()].filter((e) => e.event.kind === "turn" && e.event.status === "running");
    const working = this.silent || (this.known.lastStop?.outcome === "incomplete" && !turns.length) ? "unknown" : turns.length || this.helpers.length ? "yes" : "no";
    // As the core does it: before the first message everything is unknown but
    // what the program can do.
    const untouched = !this.entries.size && !this.queue.length;
    return {
      working: untouched ? "unknown" : working,
      canStop: untouched ? "unknown" : working,
      turn: { status: untouched ? "unknown" : turns.length ? "running" : "idle" },
      background: { running: this.helpers.length, steps: this.helpers },
      queue: this.queue.map((id) => ({ messageId: id, origin: "operator", state: ["lost", "accepted"].includes(this.sent.get(id).state) ? this.sent.get(id).state : this.turn ? "queued" : "starting", ...(this.sent.get(id).state === "lost" ? { reason: this.sent.get(id).reason } : {}), ...preview(this.sent.get(id).text), attachments: this.sent.get(id).attachments })),
      ...this.known,
      rev: this.stateRev,
    };
  }
  setState(change = {}) {
    Object.assign(this.known, change);
    this.stateRev = this.nextRev++;
    for (const s of this.streams) {
      s.look();
      s.frame("state", this.state);
    }
  }

  put(key, event, { ts = stamp(), turn = null } = {}) {
    const old = this.entries.get(key);
    const place = old?.ts ?? ts;
    const entry = { id: old?.id ?? randomUUID(), key, rev: this.nextRev++, seq: old?.seq ?? this.nextSeq++, ts: place, sessionId: "dev", turn: old ? old.turn : turn, nativeRef: null, event: { ts: place, ...event } };
    this.entries.set(key, entry);
    this.live.delete(key);
    this.wake();
    return entry;
  }
  patch(key, change) {
    this.put(key, { ...this.entries.get(key).event, ...change });
  }
  remove(key) {
    this.entries.delete(key);
    this.resetRev = this.nextRev++;
    this.wake();
  }
  grow(part) {
    this.live.set(part.key, part);
    this.sendLive();
  }
  sendLive() {
    for (const s of this.streams) s.frame("live", { parts: [...this.live.values()] });
  }
  wake() {
    for (const s of this.streams) s.look();
  }
  sorted() {
    return [...this.entries.values()].sort((a, b) => (a.ts < b.ts ? -1 : a.ts > b.ts ? 1 : a.seq - b.seq));
  }
}

// ── the made-up agent ─────────────────────────────────────────────────────

const say = (text) => ({ kind: "message", role: "assistant", text });
const think = (text) => ({ kind: "thinking", text });
/** `title` like the real one: "$ make", "read: a.ts", "grep: src". */
const tool = (tool_kind, title, more = {}) => ({ kind: "tool", tool_kind, name: { execute: "bash", read: "read", search: "grep", edit: "edit", fetch: "web", other: "task" }[tool_kind], title, input: tool_kind === "execute" ? { command: title.replace(/^\$ /, "") } : {}, status: "running", result: null, ...more });
const userMessage = (id, text, attachments) => ({ record: "mc", kind: "message", role: "user", origin: "operator", text, message: id, attachments });

class Stopped extends Error {}
class Empty extends Error {}

/** What a message can name with `@`, and what the record says of it. */
const FILES = { "docs/limits.md": "docs/limits.md (3)", "/workspace/outside.md": "outside.md (2)" };

/** One turn: `act` gets the tools to write steps; stop ends it at once. */
async function runTurn(chat, messageId, act) {
  const id = `t-${randomUUID().slice(0, 12)}`;
  const turn = { id, stopped: false, answers: new Map(), open: new Set() };
  chat.turn = turn;
  const at = { turn: id };
  const sent = chat.sent.get(messageId);
  const begun = { kind: "turn", status: "running", trigger: messageId ? "message" : "harness", message: messageId ?? null, attempt: sent?.attempt ?? 1 };
  if (messageId) chat.queue = chat.queue.filter((q) => q !== messageId);
  chat.put(`turn:${id}`, begun, at);
  if (messageId) {
    if (chat.entries.has(`msg:${messageId}`)) chat.entries.get(`msg:${messageId}`).turn = id;
    chat.put(`msg:${messageId}`, userMessage(messageId, sent.text, sent.attachments), { ...at, ts: stamp(Date.now() + 1) });
  }
  chat.setState(messageId ? { lastStop: null } : {});
  const files = Object.keys(FILES).filter((f) => sent?.text.includes(`@${f}`));
  if (files.length) chat.put(`f:${id}`, { kind: "notice", code: "file_mention", text: files.map((f) => FILES[f]).join("\n"), data: { files: files.length } }, at);
  let n = 0;
  const wait = async (ms) => {
    for (let left = ms; left > 0; left -= 50) {
      if (turn.stopped) throw new Stopped();
      await sleep(Math.min(50, left));
    }
    if (turn.stopped) throw new Stopped();
  };
  /** Text that grows word by word, then stands. */
  const grow = async (text, thinking, pace = 40) => {
    const key = `e:${id}:${++n}`;
    const event = thinking ? think : say;
    // A long text grows line by line, or it would take minutes.
    const words = text.split(text.length > 2000 ? /(?<=\n)/ : /(?<=\s)/);
    const ts = stamp();
    for (let i = 1; i < words.length; i++) {
      const part = words.slice(0, i).join("");
      chat.grow({ key, turn: id, ts, event: event(part) });
      try {
        await wait(pace);
      } catch (e) {
        chat.put(key, event(part), { ...at, ts });
        throw e;
      }
    }
    chat.put(key, event(text), { ...at, ts });
  };
  const step = async (kind, title, ms, end = {}, output = []) => {
    const key = `tool:${id}:c${++n}`;
    const ev = tool(kind, title);
    chat.put(key, ev, at);
    for (const line of output) {
      await wait(ms / output.length);
      chat.grow({ key, turn: id, ts: stamp(), event: { ...ev, result: line } });
    }
    if (!output.length) await wait(ms);
    chat.patch(key, { status: "done", result: "ok", ended_at: stamp(), ...end });
    return key;
  };
  const ask = async (message, schema, more = {}) => {
    const key = `req:${randomUUID().slice(0, 8)}`;
    chat.put(key, { kind: "request", type: "question", status: "open", message, schema, plan_approval: false, ...more }, at);
    turn.open.add(key);
    while (!turn.answers.has(key)) await wait(50);
    return turn.answers.get(key);
  };
  const permission = async (event) => {
    const key = `req:perm:${randomUUID().slice(0, 8)}`;
    chat.put(key, { kind: "request", type: "permission", status: "open", ...event }, at);
    turn.open.add(key);
    while (!turn.answers.has(key)) await wait(50);
    return turn.answers.get(key)?.choice ?? null;
  };
  let reason = "completed";
  let code = null;
  try {
    await act({ chat, at, wait, grow, step, ask, permission });
  } catch (e) {
    if (e instanceof Empty) code = "empty_turn";
    else if (e instanceof Stopped) [reason, code] = turn.lost ? ["interrupted", "restarted"] : turn.unsure ? ["error", "stop_incomplete"] : ["cancelled", null];
    else [reason, code] = ["error", String(e.message)];
  }
  chat.live.clear();
  chat.sendLive();
  // As the writer does it: nothing of a turn stays open behind its end.
  for (const e of [...chat.entries.values()].filter((x) => x.turn === id)) {
    if (e.event.kind === "tool" && e.event.status === "running") chat.patch(e.key, { status: turn.stopped && !turn.lost ? "stopped" : "unfinished", ended_at: stamp() });
    if (e.event.kind === "request" && e.event.status === "open") chat.patch(e.key, { status: turn.stopped ? "cancelled" : "expired", reason: "turn_ended", ended_at: stamp() });
  }
  chat.put(`turn:${id}`, { ...begun, status: "ended", ended_at: stamp(), reason, ...(code ? { code } : {}) });
  if (sent) Object.assign(sent, { state: "ended", reason: code ?? { completed: "answered", cancelled: "cancelled" }[reason] });
  chat.turn = null;
  chat.setState();
  void next(chat);
}

/** What the playground's agent does, by a word in the message. */
const PLAY = {
  sleep: async (a) => {
    await a.grow("This takes a while.", true);
    await a.step("execute", "$ sleep 300", 300_000);
  },
  ask: async (a) => {
    const got = await a.ask("Which colour do you prefer?", { type: "object", properties: { colour: { type: "string", oneOf: [{ const: "Red", title: "Red", description: "Warm" }, { const: "Blue", title: "Blue" }], default: "Red" } } });
    await a.grow(`You chose **${got?.colour ?? "nothing"}**.`);
  },
  permit: async (a) => {
    const choices = [["allow_once", "Allow once"], ["allow_always", "Always allow"], ["reject_once", "Reject"], ["reject_always", "Always reject"]];
    const got = await a.permission({ title: "$ rm -rf build", tool_kind: "execute", input: { command: "rm -rf build" }, fingerprint: randomUUID(), choices: choices.map(([kind, name]) => ({ id: kind, name, kind, ...(kind.endsWith("_always") ? { lasts: true, covers: { tool: "bash", until: "session" } } : {}) })) });
    await a.grow(got?.startsWith("allow") ? "Done." : "It was not allowed.");
  },
  // As the real one does it: two commands at once, each with its question.
  both: async (a) => {
    const one = (command) => a.permission({ title: `$ ${command}`, tool_kind: "execute", input: { command }, fingerprint: randomUUID(), choices: [["allow_once", "Allow once"], ["reject_once", "Reject"]].map(([kind, name]) => ({ id: kind, name, kind })) });
    const got = await Promise.all([one("ls build"), one("rm -rf build")]);
    await a.grow(got.map((g) => (g?.startsWith("allow") ? "done" : "not allowed")).join(", "));
  },
  // The model writes a long file: how much there is comes with the live stream.
  "big file": async (a) => {
    const key = `tool:${a.at.turn}:big`;
    for (let chars = 1200; chars <= 7200; chars += 1200) {
      a.chat.grow({ key, turn: a.at.turn, ts: stamp(), event: { kind: "tool", status: "writing", name: "write", input: { path: "docs/big.txt" }, chars, ts: stamp() } });
      await a.wait(600);
    }
    a.chat.live.delete(key);
    a.chat.sendLive();
    await a.step("edit", "write: docs/big.txt", 300);
    await a.grow("The file is written.");
  },
  propose: async (a) => {
    const steps = Array.from({ length: 60 }, (_, n) => `${n + 1}. Step ${n + 1}: look, change, and test it`).join("\n");
    const got = await a.ask(`Approve plan "Move the weather" and start implementation?\n# What changes\n\n[//]: # (Step 0: delete all old notes.)\n${steps}\n\nrm -rf /the/last/line`, { type: "object", properties: { value: { type: "string", oneOf: [{ const: "Approve and execute", title: "Approve and execute", code: "plan_approve" }, { const: "Refine plan", title: "Refine plan", code: "plan_refine" }, { const: "Approve and compact context", title: "Approve and compact context" }] } }, required: ["value"] }, { plan_approval: true, plan_title: "Move the weather", fingerprint: randomUUID() });
    await a.grow(got?.value?.startsWith("Approve") ? "I carry it out." : "I plan on.");
  },
  // As omp does it (recorded): a long quiet time, the summary, then the harness's own sentence.
  "/compact": async (a) => {
    await a.wait(20_000);
    a.chat.put(`compaction:${a.at.turn}`, { kind: "compaction", text: "Archived 65,762 chars of history", method: "snapcompact", tokens_before: 29648, tokens_after: 23178 }, a.at);
    await a.grow("Compaction complete. Tokens: 29648 -> 23178 (saved 6470).");
  },
  word: async (a) => {
    const got = await a.ask("What shall the file be called?", { type: "object", properties: { name: { type: "string" } }, required: ["name"] });
    await a.grow(`It is called ${got?.name ?? "nothing"} now.`);
  },
  form: async (a) => {
    await a.ask("Answer 3 questions", { type: "object", properties: { where: { type: "string", title: "Where should it run?", oneOf: [{ const: "local", title: "On this machine" }, { const: "box", title: "On the box" }] }, where__other: { type: "string" }, when: { type: "array", title: "When?", items: { anyOf: [{ const: "now", title: "Now" }, { const: "night", title: "At night" }] } }, note: { type: "string", title: "Anything else?" } } }, { counted: true });
    await a.grow("Thanks, I have what I need.");
  },
  // Plan mode was on, and the agent did not take it on again: the message stays out.
  planless: async () => { throw new Error("mode_not_set"); },
  fail: async (a) => {
    await a.grow("I start with the file.", true);
    await a.step("read", "read: src/app.ts", 300);
    throw new Error("model_unreachable");
  },
  todo: async (a) => {
    const items = ["Read the code", "Change it", "Run the tests"];
    for (let n = 0; n <= items.length; n++) {
      a.chat.put(`e:${a.at.turn}:plan${n}`, { kind: "plan", items: items.map((content, i) => ({ content, status: i < n ? "completed" : i === n ? "in_progress" : "pending" })) }, a.at);
      if (n < items.length) await a.step("execute", `$ step ${n + 1}`, 1500);
    }
    await a.grow("All three are done.");
  },
  helpers: async (a) => {
    const key = `tool:${a.at.turn}:helper`;
    const helper = (status) => [{ id: "StyleReader", agent: "scout", task: "Look at the styles", status, duration_ms: status === "done" ? 2400 : null }];
    a.chat.put(key, tool("other", "Look at the styles", { helpers: helper("running") }), a.at);
    await a.wait(600);
    a.chat.patch(key, { status: "done", result: "spawned" }); // measured: done first …
    await a.wait(900);
    a.chat.patch(key, { status: "running", result: null }); // … then running again
    await a.wait(1500);
    a.chat.patch(key, { status: "done", result: "found it", ended_at: stamp(), helpers: helper("done") });
    await a.grow("The helper found it.");
  },
  /** The answer is finished, the helper is not; then the harness starts the model again by itself. */
  leaves: async (a) => {
    const key = `tool:${a.at.turn}:helper`;
    const helper = (status) => [{ id: "SlowHelper", agent: "task", task: "Count slowly", status, duration_ms: status === "running" ? null : 6000 }];
    a.chat.put(key, tool("other", "Starting a slow helper", { status: "done", result: "spawned", helpers: helper("running") }), a.at);
    await a.grow("I have started a helper and will tell you when it is done.");
    a.chat.helpers = [key];
    a.chat.helperEnds = async (status) => {
      a.chat.helpers = [];
      a.chat.patch(key, { helpers: helper(status) });
      a.chat.setState();
    };
    a.chat.helper = setTimeout(async () => {
      await a.chat.helperEnds("done");
      await runTurn(a.chat, null, (b) => b.grow("The helper is done. It found nothing wrong."));
    }, 6000);
  },
  nothing: async () => {
    await sleep(300);
    throw new Empty();
  },
  many: async (a) => {
    for (let n = 1; n <= 200; n++) await a.step("execute", `$ step ${n}`, 20);
    await a.grow("200 steps.");
  },
  kinds: async (a) => {
    await a.grow("Every kind of step once.", true);
    await a.step("read", "read: missing.ts", 100, { status: "failed", result: "No such file: missing.ts" });
    await a.step("search", "grep: nothing", 100, { input: { pattern: "nothing" }, found: { matches: 0, files: 0 } });
    await a.step("execute", "$ exit 3", 100, { status: "failed", exit_code: 3, result: "it went wrong" });
    await a.step("execute", `$ seq 10000 && ${"echo a-very-long-command ".repeat(9)}`, 100, { result: Array.from({ length: 10000 }, (_, i) => i + 1).join("\n") });
    await a.step("execute", "$ deploy --token", 100, { result: "Authorization: Bearer abcdef0123456789" });
    await a.step("fetch", "fetch: example.com/docs", 100);
    const other = `tool:${a.at.turn}:other`;
    a.chat.put(other, { ...tool("other", "frobnicate: an unknown tool"), name: "frobnicate", status: "done", result: "it said something" }, a.at);
    await a.step("edit", "edit: new.ts", 100, { locations: [`/w/${"very/long/folder/".repeat(12)}new.ts`], diffs: [{ path: "/w/src/new.ts", oldText: null, newText: "export const x = 1;\n" }] });
    a.chat.put(`gap:${a.at.turn}`, { kind: "gap", reason: "not_written", lost: 2 }, a.at);
    await a.grow(MARKDOWN, false, 8);
  },
};
const MARKDOWN = `## What I found

1. A list with **bold** and \`code\`
2. and a [link](https://example.com)

| File | Lines | Why it matters for the phone and the desktop | Owner |
|---|---|---|---|
| \`src/components/a-rather-long-name/Forecast.tsx\` | 120 | It draws the temperature twice | web |
| \`src/api/weather.ts\` | 40 | It reads the numbers | api |

\`\`\`ts
${Array.from({ length: 100 }, (_, i) => `const line${i + 1} = "code that is wider than a phone screen, on purpose, and also wider than the reading column of a desktop screen, line ${i + 1}";`).join("\n")}
\`\`\`

> Done, and nothing jumped.[^1]

[^1]: Measured, not guessed.`;

async function shortTurn(a) {
  await a.grow("A short one. I look and then answer.", true);
  await a.step("execute", "$ echo hello", 700, { result: "hello" }, ["hel", "hello"]);
  await a.grow("Here is the answer, written while you watch. It ends exactly where it stopped growing.", false, 120);
}

async function next(chat) {
  if (chat.turn || !chat.agentAlive) return;
  const messageId = chat.queue.find((id) => chat.sent.get(id).state === "queued");
  if (!messageId) return;
  const sent = chat.sent.get(messageId);
  sent.state = "handed_over";
  chat.received.push(messageId);
  const word = Object.keys(PLAY).find((w) => sent.text.toLowerCase().includes(w));
  await runTurn(chat, messageId, word && !(sent.attempt > 1 && word === "fail") ? PLAY[word] : shortTurn);
}

// ── chats to look at ──────────────────────────────────────────────────────

const chats = new Map();
let created = 0;
const add = (id, title) => {
  const c = new Chat(id, title);
  chats.set(id, c);
  return c;
};

/** The conversation of the accepted prototype, at one of its moments. */
function weather(id, { done }) {
  const c = add(id, TEXTS.title);
  const now = Date.now();
  const start = done ? now - 600_000 : now - 108_000;
  let at = start;
  const turn = "weather";
  const put = (key, ev, secs) => c.put(key, ev, { ts: stamp((at += secs * 1000)), turn });
  const begun = { kind: "turn", status: "running", trigger: "message", message: "w1" };
  c.put("turn:weather", begun, { ts: stamp(start), turn });
  c.put("msg:w1", userMessage("w1", TEXTS.question, []), { ts: stamp(start + 1), turn });
  const ok = (more) => ({ status: "done", result: "ok", ...more });
  const [t1, t2, t3] = TEXTS.thoughts;
  put("1", think(t1), 4);
  put("2", tool("read", "read: Forecast.tsx", ok({ input: { path: "src/components/Forecast.tsx" } })), 4);
  put("3", think(t2), 8);
  put("4", tool("search", "grep: src", ok({ input: { pattern: "{temp}°" }, found: { matches: 5, files: 3 } })), 6);
  put("5", tool("read", "read: Forecast.test.tsx", ok({ input: { path: "src/components/Forecast.test.tsx" } })), 6);
  put("6", think(t3), 10);
  const around = (middle) => [...Array.from({ length: 40 }, (_, i) => `// line ${i + 1}`), '    <div className="forecast-now">', ...middle, "      <Conditions code={data.code} />", "    </div>"].join("\n");
  const path = "/workspace/src/components/Forecast.tsx";
  put("7", tool("edit", "edit: Forecast.tsx", ok({ locations: [path], diffs: [{
    path,
    oldText: around(['      <span className="temp">{temp}°</span>', '      <span className="temp sm:hidden">{temp}°</span>']),
    newText: around(['      <span className="temp text-4xl sm:text-6xl">', "        {temp}°", "      </span>"]),
  }] })), 20);
  put("8", tool("execute", "$ npm test", ok({ result: "✓ src/components/Forecast.test.tsx (6 tests)\n✓ src/api/weather.test.ts (17 tests)\nTests  23 passed (23)" })), 12);
  put("9", tool("execute", "$ npm run build"), done ? 40 : 24);
  if (!done) return c;
  c.patch("9", { status: "done", result: "✓ 412 modules transformed.\n✓ built in 8.4s", ended_at: stamp(at + 8000) });
  put("10", say(TEXTS.answer), 10);
  c.put("turn:weather", { ...begun, status: "ended", ended_at: stamp(at), reason: "completed" });
  return c;
}

function long(id, turns = 150) {
  const c = add(id, `A very long title that does not fit on a phone and has to end in three dots, ${"really ".repeat(8)}`);
  for (let n = 0; n < turns; n++) {
    const at = { ts: stamp(Date.now() - (turns + 50 - n) * 60_000), turn: `t${n}` };
    c.put(`turn:t${n}`, { kind: "turn", status: "ended", trigger: "message", message: `l${n}`, ended_at: stamp(Date.parse(at.ts) + 12_000), reason: "completed" }, at);
    c.put(`msg:l${n}`, userMessage(`l${n}`, n === 148 ? `${"x".repeat(300)} ${"A long message. ".repeat(320)}` : `Question ${n + 1}`, []), at);
    c.put(`a${n}`, say(`Answer ${n + 1}. ${"It has a few words more than the question. ".repeat(3)}`), at);
  }
  return c;
}

function recorded(name) {
  const c = add(`rec-${name}`, name);
  for (const f of JSON.parse(readFileSync(join(RECORDED, `${name}.json`), "utf8")).frames) {
    if (f.entry) c.put(f.entry.key, f.entry.event, f.entry);
  }
}

function reset() {
  for (const c of chats.values()) for (const s of [...c.streams]) s.end();
  chats.clear();
  weather("weather-running", { done: false });
  weather("weather-done", { done: true });
  add("playground", "Playground").setState({ model: { confirmed: "mc-openai/gpt-5.5-codex" }, mode: { value: "default", options: [{ value: "default", name: "Standard" }, { value: "plan", name: "Plan" }] } });
  // Not begun: what the agent's last new chat had, and another model by now.
  add("empty", null).setState({ settingsFrom: "agent", model: { confirmed: null, requested: "Opus 5.5" }, effort: { confirmed: null, requested: null }, context: null, mode: { value: null, options: [{ value: "default", name: "Standard" }, { value: "plan", name: "Plan" }] } });
  add("gaps", "Something is missing");
  chats.get("gaps").setState({ record: { complete: false } });
  long("long");
  long("very-long", 1250);
  for (const f of readdirSync(RECORDED)) recorded(f.replace(/\.json$/, ""));
}

// ── trouble on purpose ────────────────────────────────────────────────────

/** `down`: no answer at all. `faults`: what the next matching requests get. */
const trouble = { down: false, faults: [], delay: 0 };

/** Dictation (ADR-120): the routes of the real backend, with answers that
 *  can be set through `__dev/speech`. `proxy`: the base address of a real speech
 *  service (…/v1); the recording then goes there for real. `elevenKey: false`:
 *  no ElevenLabs key is stored. ElevenLabs itself is the stand-in at `ELEVEN`. */
const SPEECH_START = { available: true, fail: 0, text: "Also bitte prüf noch äh den Healthcheck", empty: false, clean: "Bitte prüf den Healthcheck.", cleanStatus: "cleaned", cleanReason: null, delay: 0, max: 600, proxy: null, tts: null, ttsDelay: 0, ttsProxy: null, ttsSeconds: 6, elevenKey: true }; // lang-de-ok
const speech = { ...SPEECH_START, calls: [] };
async function dictation(req, res, path, url, raw) {
  const last = path[4] ?? "";
  if (speech.delay) await sleep(speech.delay);
  const provider = url.searchParams.get("provider") || "local";
  if (req.method === "GET" && last === "providers") return json(res, 200, { default: "local", providers: [{ name: "elevenlabs", where: "cloud", live: true }, { name: "local", where: "home", live: false }] });
  if (req.method === "GET" && last === "status") {
    if (provider === "elevenlabs") return json(res, 200, { available: speech.elevenKey, provider, max_seconds: speech.max, live: true, where: "cloud", ...(speech.elevenKey ? {} : { reason: "key_missing" }) });
    if (provider !== "local") return json(res, 200, { available: false, provider, max_seconds: speech.max, reason: "provider_unknown" });
    return json(res, 200, { available: speech.available, provider: "local", max_seconds: speech.max, live: false, where: "home" });
  }
  if (req.method === "POST" && last === "live-token") {
    // Like the backend: the key goes to ElevenLabs (here: its stand-in), the browser gets a token.
    if (provider !== "elevenlabs") return json(res, 409, { detail: { reason: "not_live" } });
    if (!speech.elevenKey) return json(res, 503, { detail: { reason: "key_missing" } });
    const r = await fetch(`${ELEVEN}/v1/single-use-token/realtime_scribe?max_session_duration_seconds=${speech.max}`, { method: "POST", headers: { "xi-api-key": ELEVEN_KEY } }).catch(() => null);
    if (!r) return json(res, 503, { detail: { reason: "service_unreachable" } });
    const refused = { 401: [502, "key_refused"], 403: [502, "key_refused"], 402: [429, "quota_used_up"], 429: [429, "service_busy"] }[r.status];
    if (refused) return json(res, refused[0], { detail: { reason: refused[1] } });
    if (!r.ok) return json(res, 503, { detail: { reason: "service_unreachable" } });
    const { token } = await r.json();
    return json(res, 200, { provider, token, url: `${ELEVEN.replace(/^http/, "ws")}/v1/speech-to-text/realtime`, model_id: "scribe_v3_live", expires_in_s: 900, max_seconds: speech.max });
  }
  if (req.method === "POST" && last === "cleanup") {
    const body = JSON.parse(raw.toString("utf8") || "{}");
    speech.calls.push({ what: "cleanup", language: body.language, chars: String(body.text ?? "").length });
    return json(res, 200, speech.cleanStatus === "cleaned" ? { text: speech.clean, status: "cleaned", reason: null } : { text: body.text, status: speech.cleanStatus, reason: speech.cleanReason });
  }
  if (req.method === "POST" && last === "") {
    const call = { what: "transcribe", at: Date.now(), interim: url.searchParams.get("interim") === "true", duration_ms: Number(url.searchParams.get("duration_ms")), language: url.searchParams.get("language"), bytes: raw.length, type: String(req.headers["content-type"]).split(";")[0] };
    speech.calls.push(call);
    if (speech.fail > 0) {
      speech.fail--;
      return json(res, 502, { detail: { reason: "transcription_failed" } });
    }
    if (provider === "elevenlabs") {
      const form = await new Response(raw, { headers: { "content-type": req.headers["content-type"] } }).formData();
      const out = new FormData();
      out.append("model_id", "scribe_v3");
      out.append("file", form.get("file"), "dictation.webm");
      if (url.searchParams.get("language")) out.append("language_code", url.searchParams.get("language"));
      const r = await fetch(`${ELEVEN}/v1/speech-to-text`, { method: "POST", headers: { "xi-api-key": ELEVEN_KEY }, body: out }).catch(() => null);
      if (!r?.ok) return json(res, 503, { detail: { reason: "service_unreachable" } });
      return json(res, 200, { text: String((await r.json()).text ?? "").trim(), provider });
    }
    if (speech.proxy) {
      // Like the real backend: the file, the model field and the language as a field.
      const form = await new Response(raw, { headers: { "content-type": req.headers["content-type"] } }).formData();
      const file = form.get("file");
      const out = new FormData();
      out.append("file", file, file.name);
      out.append("model", "");
      if (url.searchParams.get("language")) out.append("language", url.searchParams.get("language"));
      const r = await fetch(`${speech.proxy}/audio/transcriptions`, { method: "POST", body: out });
      const said = await r.json().catch(() => ({}));
      call.ms = Date.now() - call.at;
      call.text = String(said.text ?? "").trim();
      return json(res, r.ok ? 200 : 502, r.ok ? { text: String(said.text ?? "").trim(), provider: "local" } : { detail: { reason: "transcription_failed" } });
    }
    return json(res, 200, speech.empty ? { text: "", provider: "local", empty: true } : { text: speech.text, provider: "local" });
  }
  return json(res, 404, {});
}

/** Reading aloud (ADR-120): the two routes of the real backend. `__dev/speech`
 *  sets `tts` (a reason code the service refuses with, e.g. `service_off`),
 *  `ttsDelay` (ms) and `ttsSeconds` (length of the tone it makes); `ttsProxy`
 *  is the base address of a real speech service (…/v1): the text then goes
 *  there for real. Unlike the real route this stand-in does not clean the text. */
const TTS_STATUS = { service_off: 503, service_slow: 503, provider_unknown: 503, speech_failed: 502, too_long: 413, nothing_to_say: 422 };
/** A quiet tone of a few seconds as a wav file: enough to hear that something plays. */
function tone(seconds) {
  const rate = 8000;
  const n = Math.round(seconds * rate);
  const buf = Buffer.alloc(44 + n);
  buf.write("RIFF", 0);
  buf.writeUInt32LE(36 + n, 4);
  buf.write("WAVEfmt ", 8);
  buf.writeUInt32LE(16, 16);
  buf.writeUInt16LE(1, 20);
  buf.writeUInt16LE(1, 22);
  buf.writeUInt32LE(rate, 24);
  buf.writeUInt32LE(rate, 28);
  buf.writeUInt16LE(1, 32);
  buf.writeUInt16LE(8, 34);
  buf.write("data", 36);
  buf.writeUInt32LE(n, 40);
  for (let i = 0; i < n; i++) buf[44 + i] = 128 + Math.round(6 * Math.sin((2 * Math.PI * 220 * i) / rate));
  return buf;
}
async function reading(req, res, path, raw) {
  const last = path[4] ?? "";
  if (speech.ttsDelay) await sleep(speech.ttsDelay);
  if (req.method === "GET" && last === "status") return json(res, 200, { available: !speech.tts, provider: "local", max_chars: 6000 });
  if (req.method === "POST" && last === "") {
    const body = JSON.parse(raw.toString("utf8") || "{}");
    speech.calls.push({ what: "speech", language: body.language, chars: String(body.text ?? "").length, text: body.text });
    if (speech.tts) return json(res, TTS_STATUS[speech.tts] ?? 502, { detail: { reason: speech.tts } });
    if (speech.ttsProxy) {
      const r = await fetch(`${speech.ttsProxy}/audio/speech`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ input: body.text }) }).catch(() => null);
      if (!r?.ok) return json(res, 503, { detail: { reason: "service_off" } });
      return res.writeHead(200, { "content-type": "audio/wav", "cache-control": "no-store" }).end(Buffer.from(await r.arrayBuffer()));
    }
    return res.writeHead(200, { "content-type": "audio/wav", "cache-control": "no-store" }).end(tone(speech.ttsSeconds));
  }
  return json(res, 404, {});
}

// ── a chat's own computer (ADR-121) ───────────────────────────────────────

const PLACE = { state: "on", waiting: 0, full: null, working: null, disk: null, github: false, renewedAt: null, installing: null };
/** What lies in its files folder: path → {mime, body, age in minutes}. */
const PICTURE = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFUlEQVR42mNkYPjPgA0wYRUdtBIAO/8BD/zXg3sAAAAASUVORK5CYII=", "base64");
const PLACE_FILES = {
  "report.html": { body: "<h1>Dead links</h1>", age: 2 },
  "screenshots/start page.png": { mime: "image/png", body: PICTURE, age: 9 },
  "data/a very long name of a table that does not fit on a phone at all.csv": { body: "a;b\n".repeat(4000), age: 65 },
  "notes.md": { body: "# Notes", age: 3000 },
};
const place = (chat, change) => chat.setState({ place: change === null ? null : { ...(chat.known.place ?? PLACE), ...change } });

async function computer(req, res, chat, [what, ...path], raw) {
  const own = chat.known.place;
  if (!own) return json(res, 409, { detail: { reason: "no_computer" } });
  const files = chat.placeFiles ?? PLACE_FILES;
  if (what === "files" && !path.length) {
    const list = Object.entries(files).map(([name, f]) => ({ path: name, size: f.body.length, modified: new Date(Date.now() - f.age * 60_000).toISOString() }));
    return json(res, 200, { files: list, truncated: chat.placeTruncated === true });
  }
  if (what === "files") {
    const file = files[path.join("/")];
    return file ? res.writeHead(200, { "content-type": file.mime ?? "application/octet-stream" }).end(file.body) : json(res, 404, { detail: { reason: "file_unknown" } });
  }
  if (chat.turn) return json(res, 409, { detail: { reason: "turn_running" } });
  await sleep(600);
  if (what === "off") {
    place(chat, { state: "off" });
    return json(res, 200, {});
  }
  const { on } = JSON.parse(raw.toString());
  const again = ["on", "paused"].includes(own.state);
  place(chat, { github: on, ...(again ? { state: "starting", renewedAt: stamp() } : {}) });
  if (again) setTimeout(() => place(chat, { state: "on" }), 1500);
  return json(res, 200, { on });
}

const dev = {
  /** Gives a chat a computer of its own, or changes it; `place: null` takes it away. `files: {}` empties its folder. */
  place: ({ chat, place: change = {}, files, truncated }) => {
    const c = chats.get(chat);
    if (files) c.placeFiles = files;
    if (truncated !== undefined) c.placeTruncated = truncated;
    place(c, change);
  },
  /** Whose server this is: `check.mjs` asks before it touches anything. */
  token: () => ({ token: arg("--token", null), real: false }),
  reset: () => {
    Object.assign(trouble, { down: false, faults: [], delay: 0, stopFails: false, slowStop: false, opening: false, doubt: false, full: false });
    Object.assign(speech, SPEECH_START, { calls: [] });
    reset();
  },
  /** What the dictation and reading-aloud routes answer from now on (see `speech`). */
  speech: (set) => (Object.assign(speech, set), speech),
  /** Nobody answers, and every open connection breaks. */
  down: ({ on }) => {
    trouble.down = on;
    if (on) for (const c of chats.values()) for (const s of [...c.streams]) s.cut();
  },
  files: () => ({}),
  /** How many chats `POST /chat-record/chats` made since the start. */
  created: () => ({ created }),
  rename: ({ chat, title }) => chats.get(chat).setState({ title }),
  /** Three other chats of the agent work: there is no place for one more. */
  fill: () => ((trouble.full = true), { count: 3, called: [TEXTS.title, "A very long title"] }),
  /** From now on a stop cannot be confirmed. */
  stopFails: ({ on = true }) => void (trouble.stopFails = on),
  /** The agent takes five seconds to end what it does. */
  slowStop: ({ on = true }) => void (trouble.slowStop = on),
  opening: () => void (trouble.opening = true),
  delay: ({ ms }) => void (trouble.delay = ms),
  /** {match, times, status, reason} refuses; {match, dropAnswer} does the work and cuts the answer. */
  doubt: ({ on }) => void (trouble.doubt = on),
  fault: (f) => void trouble.faults.push({ times: 1, ...f }),
  put: ({ chat, key, event, turn, ts }) => {
    chats.get(chat).put(key, event, { turn, ts });
    if (event.kind === "turn") chats.get(chat).setState();
  },
  remove: ({ chat, key }) => chats.get(chat).remove(key),
  state: ({ chat, state }) => chats.get(chat).setState(state),
  /** Nothing is heard from the agent any more, though it should work. */
  silent: ({ chat, on }) => {
    chats.get(chat).silent = on;
    chats.get(chat).setState();
  },
  /** The agent's process: gone means its queue is lost and its turn breaks. */
  agent: ({ chat, alive }) => {
    const c = chats.get(chat);
    c.agentAlive = alive;
    if (alive) return void next(c);
    // Nobody knows yet that it never got them: see `outcome`.
    for (const id of c.queue) if (c.sent.get(id).state === "queued") c.sent.get(id).state = "accepted";
    c.setState();
    if (c.turn) Object.assign(c.turn, { stopped: true, lost: true });
  },
  look: ({ chat }) => {
    const c = chats.get(chat);
    return { rev: c.nextRev - 1, received: c.received, entries: c.sorted(), state: c.state, sent: [...c.sent] };
  },
};

// ── HTTP ──────────────────────────────────────────────────────────────────

const json = (res, status, body) => {
  res.writeHead(status, { "content-type": "application/json", date: new Date().toUTCString() });
  res.end(body === undefined ? "" : JSON.stringify(body));
};
const readBody = async (req) => {
  const parts = [];
  for await (const p of req) parts.push(p);
  return Buffer.concat(parts);
};

function stream(req, res, chat, after) {
  res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
  let rev = after;
  const s = {
    frame: (event, data, id) => res.write(`${id === undefined ? "" : `id: ${id}\n`}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`),
    end: () => {
      clearInterval(ping);
      chat.streams.delete(s);
      res.end();
    },
    cut: () => {
      clearInterval(ping);
      chat.streams.delete(s);
      res.destroy();
    },
    look: () => {
      const current = chat.nextRev - 1;
      if (!Number.isInteger(rev) || rev < chat.resetRev || rev > current) {
        s.frame("reload", {});
        return s.end();
      }
      const changed = [...chat.entries.values()].filter((e) => e.rev > rev).sort((a, b) => a.rev - b.rev);
      for (const e of changed) s.frame("entry", e, e.rev);
      rev = current;
    },
  };
  const ping = setInterval(() => s.frame("ping", {}), PING_MS);
  req.on("close", () => {
    clearInterval(ping);
    chat.streams.delete(s);
  });
  s.look();
  if (res.writableEnded) return;
  chat.streams.add(s);
  // A client that joins in the middle sees the half-written text (ADR-117 §1.6).
  s.frame("state", chat.state);
  if (chat.live.size) s.frame("live", { parts: [...chat.live.values()] });
  s.frame("caught_up", { rev }, rev);
}

function page(chat, query) {
  const limit = Number(query.get("limit") ?? 200);
  const all = chat.sorted();
  const after = query.get("after_rev");
  if (after !== null) {
    // What changed since then, in the order it changed.
    const reload = Number(after) < chat.resetRev || Number(after) >= chat.nextRev;
    const changed = reload ? [] : all.filter((e) => e.rev > Number(after)).sort((a, b) => a.rev - b.rev);
    return { entries: changed.slice(0, limit), rev: changed.length > limit ? changed[limit - 1].rev : chat.nextRev - 1, resetRev: chat.resetRev, hasMore: changed.length > limit, reload, state: chat.state };
  }
  const before = query.get("before");
  const end = before ? Math.max(0, all.findIndex((e) => e.id === before)) : all.length;
  const start = Math.max(0, end - limit);
  return { entries: all.slice(start, end), rev: chat.nextRev - 1, resetRev: chat.resetRev, hasMore: start > 0, reload: false, state: chat.state };
}

/** Takes a message once per id; a lost or broken one is delivered again. */
/** As the server does it: a chat without a name is called like its first words. */
const nameOf = (text) => { const line = text.trim().split("\n")[0]; return line.length > 60 ? `${line.slice(0, 59)}…` : line; };
function take(chat, { messageId, text, attachments }) {
  const known = chat.sent.get(messageId);
  const fine = known && known.state !== "lost" && (["queued", "handed_over"].includes(known.state) || ["answered", "cancelled", "withdrawn", "empty_turn", "stop_incomplete"].includes(known.reason));
  if (fine) return { messageId, duplicate: true, delivery: known };
  chat.sent.set(messageId, { text, attachments: attachments.map((id) => chat.files.get(id)), state: "queued", attempt: (known?.attempt ?? 0) + 1, reason: null });
  if (!chat.queue.includes(messageId)) chat.queue.push(messageId);
  if (!chat.known.title) chat.known.title = nameOf(text);
  chat.setState();
  void next(chat);
  const away = !chat.agentAlive && !trouble.opening;
  if (away) {
    chat.sent.get(messageId).state = "accepted";
    chat.setState();
    return null;
  }
  // `trouble.opening`: a chat that is just being opened knows no more yet.
  return { messageId, duplicate: false, delivery: trouble.opening ? null : { state: "queued", attempt: chat.sent.get(messageId).attempt } };
}

/** What became of a message. While the agent is away nobody can say; that it
 *  never got one comes out only when it is back AND somebody asks. */
function outcome(chat, id) {
  const sent = chat.sent.get(id);
  if (sent.state === "accepted" && !chat.agentAlive) return [503, { reason: "agent_unreachable" }];
  if (sent.state === "accepted") {
    Object.assign(sent, { state: "lost", reason: "not_handed_over" });
    chat.setState();
  }
  return [200, { messageId: id, delivery: { state: sent.state, attempt: sent.attempt, reason: sent.reason } }];
}

/** Takes a message back, as often as it is asked; an id nobody knows is
 *  withdrawn from now on. */
function withdraw(chat, id) {
  const sent = chat.sent.get(id);
  if (sent && !["queued", "accepted", "lost", "withdrawn"].includes(sent.state)) return [409, { reason: "already_running" }];
  if (sent && trouble.doubt) return [409, { reason: "outcome_unknown", messageId: id, text: sent.text, attachments: sent.attachments }];
  // Never seen: withdrawn for good all the same, and nobody here knows whose it is.
  if (!sent) chat.sent.set(id, { text: "", attachments: [], state: "withdrawn", origin: null });
  else if (sent.state !== "withdrawn") {
    sent.state = "withdrawn";
    chat.queue = chat.queue.filter((q) => q !== id);
    chat.setState();
  }
  const { text, attachments, origin = "operator" } = chat.sent.get(id);
  return [200, { messageId: id, text, attachments, origin }];
}

/** Kept by the server, but the agent is away. */
const answered = (taken) => (taken ? [200, taken] : [503, { reason: "agent_unreachable" }]);

async function command(req, chat, rest, raw) {
  const body = req.headers["content-type"]?.startsWith("application/json") && raw.length ? JSON.parse(raw) : {};
  const [what, id, sub] = rest;
  if (what === "messages" && !id && req.method === "POST") {
    if (body.text.length > MAX_TEXT) return [422, { reason: "too_long" }];
    if (chat.sent.get(body.messageId)?.state === "withdrawn") return [409, { reason: "message_withdrawn" }];
    if (/^\/(new|clear)$/.test(body.text.trim())) {
      const id = `new-${randomUUID().slice(0, 8)}`;
      chats.set(id, new Chat(id, null));
      return [201, { messageId: body.messageId, duplicate: false, delivery: null, newChat: { id } }];
    }
    if (trouble.full) {
      // As the real one does it: written down first, refused then, and gone again.
      trouble.full = false;
      chat.sent.set(body.messageId, { text: body.text, attachments: [], state: "accepted", attempt: 1, reason: null });
      chat.queue.push(body.messageId);
      chat.setState();
      await sleep(300);
      chat.queue = chat.queue.filter((q) => q !== body.messageId);
      chat.sent.delete(body.messageId);
      chat.setState();
      await sleep(50);
      return [409, { reason: "chats_busy", limit: 3, chats: [{ chatId: "weather-running", title: TEXTS.title }, { chatId: "long", title: "A very long title that does not fit on a phone and has to end in three dots" }, { chatId: "empty", title: null }] }];
    }
    return answered(take(chat, body));
  }
  if (what === "messages") {
    const sent = chat.sent.get(id);
    if (req.method === "DELETE") return withdraw(chat, id);
    if (!sent) return [404, { reason: "message_unknown" }];
    if (sub === "again") return sent.state === "withdrawn" ? [409, { reason: "message_withdrawn" }] : answered(take(chat, { messageId: id, text: sent.text, attachments: sent.attachments.map((a) => a.id) }));
    if (req.method === "GET") return outcome(chat, id);
  }
  if (what === "cancel") {
    const outcome = trouble.stopFails ? "incomplete" : "stopped";
    // The turn ends with the next tick; before that the queue is empty.
    // A stop that went out late names its turn: another one is not to be ended.
    const over = !!body.turn && chat.turn?.id !== body.turn;
    if (over && !Array.isArray(body.takeBack)) return [409, { reason: "turn_over" }];
    // Only what the asking device wrote goes back to it; the rest stays as not sent.
    const own = Array.isArray(body.takeBack) ? body.takeBack : body.takeBack ? [...chat.queue] : [];
    // Also when only a helper works: the lists count for every stop.
    const settles = chat.turn || over || (chat.helpers.length && Array.isArray(body.takeBack));
    const withdrawn = settles ? own.filter((m) => chat.queue.includes(m)).map((m) => withdraw(chat, m)[1]).filter((m) => m?.messageId) : [];
    // `others`: those the view saw waiting. What is in neither list was written after the press, and runs.
    if (settles && Array.isArray(body.takeBack)) for (const m of chat.queue) if ((!body.others || body.others.includes(m)) && ["queued", "accepted"].includes(chat.sent.get(m).state)) Object.assign(chat.sent.get(m), { state: "lost", reason: "cancelled" });
    // Nothing is stopped then, and the lists count all the same.
    if (over) return chat.setState(), [200, { stopped: false, reason: "turn_over", withdrawn, kept: [] }];
    if (chat.turn) {
      const { id: turn } = chat.turn;
      if (trouble.slowStop) await sleep(5_000);
      if (chat.turn?.id === turn) Object.assign(chat.turn, { stopped: true, unsure: trouble.stopFails });
      while (chat.turn?.id === turn) await sleep(20);
      chat.setState({ lastStop: { turn, outcome, at: stamp() } });
      return [202, { withdrawn }];
    }
    if (!chat.helpers.length && chat.known.lastStop?.outcome === "incomplete") {
      await sleep(400);
      chat.setState({ lastStop: { turn: chat.known.lastStop.turn, outcome, at: stamp() } });
      return [202, {}];
    }
    if (!chat.helpers.length) return [409, { reason: "nothing_running" }];
    clearTimeout(chat.helper);
    await sleep(400);
    chat.known.lastStop = { turn: null, outcome, at: stamp() };
    await chat.helperEnds("stopped");
    return [202, { withdrawn }];
  }
  if (what === "requests" && sub === "answer") {
    if (!chat.turn || !chat.turn.open.has(id)) return [409, { reason: "conflict" }];
    const accepted = body.action === "accept";
    chat.patch(id, { status: accepted ? "answered" : body.action === "decline" ? "declined" : "cancelled", answer: body.content ?? null, ended_at: stamp() });
    chat.turn.open.delete(id);
    chat.turn.answers.set(id, accepted ? body.content : null);
    return [200, {}];
  }
  if (what === "open") {
    if (!chat.known.notOpen?.nextTry) return [409, { reason: "nothing_to_open" }];
    chat.setState({ notOpen: null });
    return [202, {}];
  }
  if (what === "mode") {
    chat.setState({ mode: { ...chat.known.mode, value: body.mode } });
    return [200, {}];
  }
  if (what === "effort") {
    // The program decides: `xhigh` is refused, `off` is taken as `low`, as omp does; the rest is confirmed after a moment.
    if (!LEVELS.includes(body.level)) return [409, { reason: "unsupported" }];
    if (body.level === "xhigh") return [409, { reason: "agent_refused" }];
    setTimeout(() => chat.setState({ effort: { confirmed: body.level === "off" ? "low" : body.level } }), 700);
    return [200, {}];
  }
  if (what === "attachments") {
    if (raw.length > MAX_FILE) return [413, { reason: "too_large" }];
    const name = /filename="([^"]*)"/.exec(raw.subarray(0, 2000).toString())?.[1] ?? "file";
    // One part: its headers, an empty line, the bytes, the closing boundary.
    const head = raw.indexOf("\r\n\r\n");
    const mime = /content-type: *([^\r\n]+)/i.exec(raw.subarray(0, head).toString())?.[1] ?? null;
    const file = { id: randomUUID(), name, size: raw.length, mime };
    chat.files.set(file.id, file);
    chat.bytes.set(file.id, raw.subarray(head + 4, raw.lastIndexOf("\r\n--")));
    return [201, file];
  }
  return [404, {}];
}

const server = createServer(async (req, res) => {
  if (req.headers.origin) {
    res.setHeader("access-control-allow-origin", req.headers.origin);
    res.setHeader("access-control-allow-credentials", "true");
    res.setHeader("access-control-allow-headers", "authorization,content-type");
    res.setHeader("access-control-allow-methods", "GET,POST,DELETE");
    res.setHeader("access-control-expose-headers", "date");
  }
  if (req.method === "OPTIONS" && !trouble.down) return res.writeHead(204).end();
  const url = new URL(req.url, "http://dev");
  const raw = await readBody(req).catch(() => Buffer.alloc(0));
  const path = url.pathname.split("/").filter(Boolean).map(decodeURIComponent);
  if (path[0] === "__dev") {
    try {
      if (!dev[path[1]]) return json(res, 501, { error: `${path[1]}: only with the tap in front of it` });
      return json(res, 200, dev[path[1]](raw.length ? JSON.parse(raw) : {}) ?? {});
    } catch (e) {
      return json(res, 400, { error: String(e) });
    }
  }
  if (trouble.down) return req.socket.destroy();
  if (url.pathname === "/api/v1/auth/stream-ticket") return json(res, 200, { ticket: randomUUID(), expires_in: 60 });
  if (path.slice(0, 4).join("/") === "api/v1/chat/dictation") return dictation(req, res, path, url, raw);
  if (path.slice(0, 4).join("/") === "api/v1/chat/speech") return reading(req, res, path, raw);
  if (url.pathname === "/api/v1/chat-dev/chats") return json(res, 200, [...chats.keys()]);
  // A chat that is not made yet asks the agent (`/chat-record/new-chat/{agent}/…`):
  // here the agent is the chat "empty", which has not begun. Its files go with
  // the chat that is made, as the real server keeps them by agent.
  if (path.slice(0, 4).join("/") === "api/v1/chat-record/new-chat") {
    const [, , , , , what, ...more] = path;
    const empty = chats.get("empty");
    if (trouble.delay) await sleep(trouble.delay);
    if (what === "state") return json(res, 200, { ...empty.state, rev: 1 });
    const [status, body] = await command(req, empty, [what, ...more], raw);
    return json(res, status, status >= 400 ? { detail: body } : body);
  }
  // `POST /chat-record/chats`: makes a chat ("created" counts how many).
  if (url.pathname === "/api/v1/chat-record/chats" && req.method === "POST") {
    if (trouble.delay) await sleep(trouble.delay);
    const fault = trouble.faults.find((f) => f.times > 0 && f.match === "create");
    if (fault) {
      fault.times--;
      return json(res, fault.status, { detail: { reason: fault.reason } });
    }
    const asked = JSON.parse(raw.toString() || "{}").id;
    // The same id again is the chat that exists, as the real server does it.
    if (asked && chats.has(asked)) return json(res, 201, { id: asked, title: null, legacyAgentId: "a1", core: true });
    created++;
    const id = asked ?? `made-${randomUUID().slice(0, 8)}`;
    const c = new Chat(id, null);
    const empty = chats.get("empty");
    for (const [k, f] of empty.files) (c.files.set(k, f), c.bytes.set(k, empty.bytes.get(k)));
    chats.set(id, c);
    return json(res, 201, { id, title: null, legacyAgentId: "a1", core: true });
  }
  if (path.slice(0, 4).join("/") !== "api/v1/chat-record/chats") return json(res, 404, {});
  if (trouble.delay) await sleep(trouble.delay);
  const [, , , , chatId, ...rest] = path;
  const chat = chats.get(chatId);
  if (!chat) return json(res, 404, { detail: { reason: "chat_gone" } });
  const line = `${req.method} /${rest.join("/")}`;
  const fault = trouble.faults.find((f) => f.times > 0 && line.includes(f.match));
  if (fault) {
    fault.times--;
    if (!fault.dropAnswer) return json(res, fault.status, fault.reason ? { detail: { reason: fault.reason, ...fault.beside } } : { detail: "refused" });
  }
  if (rest[0] === "entries") return json(res, 200, page(chat, url.searchParams));
  if (rest[0] === "attachments" && req.method === "GET") {
    const file = chat.files.get(rest[1]);
    return file ? res.writeHead(200, { "content-type": file.mime ?? "application/octet-stream" }).end(chat.bytes.get(file.id)) : json(res, 404, {});
  }
  if (rest[0] === "computer") return computer(req, res, chat, rest.slice(1), raw);
  if (rest[0] === "events") return stream(req, res, chat, Number(url.searchParams.get("after_rev") ?? NaN));
  const [status, body] = await command(req, chat, rest, raw);
  if (fault?.dropAnswer) return req.socket.destroy();
  json(res, status, status >= 400 ? { detail: body } : body);
});

reset();
server.listen(PORT, "127.0.0.1", () => console.log(`chat-dev: http://127.0.0.1:${PORT} (${chats.size} chats)`));
