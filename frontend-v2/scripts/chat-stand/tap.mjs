#!/usr/bin/env node
/**
 * Stands between the view and a chat server, the same for both servers:
 *
 *   node scripts/chat-stand/tap.mjs --to http://127.0.0.1:8199 --port 8198 --token <t> --record dev.json
 *   node scripts/chat-stand/tap.mjs --to http://127.0.0.1:18100 --stand <folder>/stand.json …
 *
 * - It causes trouble on the way (`/__dev/down`, `delay`, `fault`), so that the
 *   real backend can be cut off like the development server.
 * - It writes down the form of everything that passes: requests, answers and
 *   frames, without their words. `diff.mjs` compares two such records.
 * - It names its token. `check.mjs` asks for it first and touches nothing that
 *   answers with another one: a port can belong to somebody else.
 *
 * With `--stand` the other `/__dev/…` calls are done on the real stand as far as
 * they have a meaning there; the rest answers 501.
 */
import { createServer, request } from "node:http";
import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const HERE = dirname(fileURLToPath(import.meta.url));
const arg = (name, fallback) => (process.argv.includes(name) ? process.argv[process.argv.indexOf(name) + 1] : fallback);
const TO = new URL(arg("--to"));
const PORT = Number(arg("--port", 8198));
const TOKEN = arg("--token");
const RECORD = arg("--record", null);
const STAND = arg("--stand", null) && JSON.parse(readFileSync(arg("--stand"), "utf8"));
if (!TOKEN) throw new Error("--token is missing");

// ── what passed, by its form ─────────────────────────────────────────────

/** path -> {types, words}: the words only of what is a closed list. */
const seen = {};
const CLOSED = /(^|\.)(kind|status|role|origin|record|tool_kind|reason|code|state|working|canStop|outcome|type|trigger|cancel|queue|name|form)$/;
/** Ids and keys would make every record different. */
const isId = (v) => /[0-9a-f]{8}-|\d{4}-\d\d-\d\dT|^\d+$/.test(v);
function note(where, value) {
  const type = value === null ? "null" : Array.isArray(value) ? "list" : typeof value;
  const at = (seen[where] ??= { types: {}, words: {} });
  at.types[type] = (at.types[type] ?? 0) + 1;
  if (type === "string" && CLOSED.test(where) && value.length < 40 && !isId(value)) at.words[value] = (at.words[value] ?? 0) + 1;
  if (type === "list") for (const v of value) note(`${where}[]`, v);
  if (type === "object") for (const [k, v] of Object.entries(value)) note(`${where}.${isId(k) ? "*" : k}`, v);
}
/** An entry's fields belong to its kind: a tool's `status` is not a turn's. */
function noteEntry(where, e) {
  const { event, ...rest } = e;
  note(where, rest);
  note(`${where}<${event?.kind}>`, event);
  if (event?.key ?? e.key) note(`${where}<${event?.kind}>.key.form`, String(e.key).replace(/[0-9a-f-]{16,}/g, "<id>").replace(/\d+/g, "N"));
}
function noteBody(where, body) {
  if (!body || typeof body !== "object") return note(where, body);
  const { entries, ...rest } = body;
  note(where, rest);
  for (const e of Array.isArray(entries) ? entries : []) noteEntry("entry", e);
}
const save = () => RECORD && writeFileSync(RECORD, JSON.stringify(Object.fromEntries(Object.entries(seen).sort(([a], [b]) => (a < b ? -1 : 1))), null, 1));
const template = (path) => path.replace(/chats\/[^/]+/, "chats/{chat}").replace(/(messages|attachments|requests)\/[^/?]+/, "$1/{id}").replace(/\?.*/, "");

// ── trouble on the way ───────────────────────────────────────────────────

const trouble = { down: false, delay: 0, faults: [], events: null };
const open = new Set();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const sh = promisify(execFile);
const stand = (...a) => sh("sh", [join(HERE, "stand.sh"), ...a], { timeout: 60_000 }).then((r) => r.stdout.trim());
const call = async (path) => (await fetch(new URL(path, TO), { headers: { authorization: `Bearer ${STAND.token}` } })).json();
let chat = STAND?.chat ?? null;

const control = {
  token: () => ({ token: TOKEN, real: !!STAND, model: STAND?.model ?? null, chat, login: STAND && { token: STAND.token, user: STAND.user } }),
  down: ({ on }) => {
    trouble.down = on;
    if (on) for (const s of open) s.destroy();
    return {};
  },
  delay: ({ ms }) => ((trouble.delay = ms), {}),
  /** How many live streams are open through here. */
  streams: () => ({ open: open.size }),
  /** The live stream alone does not work: `refused` at once, or `silent` (open, and nothing comes). Everything else goes. */
  events: ({ are = null }) => {
    trouble.events = are;
    if (are) for (const s of open) s.destroy();
    return {};
  },
  fault: (f) => (trouble.faults.push({ times: 1, ...f }), {}),
};
let alive = true;
let frozen = false;
let asks = false;
let slow = false;
let broken = false;
/** The agent dies, or comes back and is ready: a check that ended early must not leave it dead for the next. */
async function agent(on) {
  if (on === alive) return {};
  await stand("box", on ? "daemon" : "kill");
  for (let i = 0; on && i < 60; i++) {
    if (await stand("box", "ready").then(() => true, () => false)) break;
    await sleep(500);
  }
  alive = on;
  return {};
}
const TEXTS = JSON.parse(readFileSync(process.env.CHAT_STAND_TEXTS ?? join(HERE, "../chat-dev/texts.json"), "utf8"));
const head = { authorization: `Bearer ${STAND?.token}`, "content-type": "application/json" };
/** A new chat; `text` is sent to it, and `until` says when it is as far as it should be. */
async function fresh(text, until) {
  const id = JSON.parse(await stand("chat")).chat;
  if (!text) return id;
  await fetch(new URL(`/api/v1/chat-record/chats/${id}/messages`, TO), { method: "POST", headers: head, body: JSON.stringify({ messageId: randomUUID(), text, attachments: [] }) });
  for (let i = 0; i < 120; i++) {
    const page = await call(`/api/v1/chat-record/chats/${id}/entries?limit=1000`);
    if (until(page.entries.map((e) => e.event), page)) return id;
    await sleep(250);
  }
  throw new Error(`the stand's agent did not come so far: ${text}`);
}
const ended = (events) => events.some((e) => e.kind === "turn" && e.status === "ended");
async function long(turns, gap) {
  const id = await fresh();
  await stand("long", id, String(turns), await fresh("short", ended), ...(gap ? [String(gap)] : []));
  for (let i = 0; i < 240; i++) {
    const { entries } = await call(`/api/v1/chat-record/chats/${id}/entries?limit=10`);
    if (entries.some((e) => (e.event.text ?? "").startsWith(`Answer ${turns}.`))) return id;
    await sleep(500);
  }
  throw new Error("the long chat was not read in");
}
class NotHere extends Error {}
/** The chats the development server has ready: here the real agent works them through. */
const PREPARED = {
  playground: () => chat,
  empty: () => fresh(),
  "weather-done": async () => (await stand("box", "weather", "fast"), fresh(TEXTS.question, ended)),
  "weather-running": async () => (await stand("box", "weather", "slow"), fresh(TEXTS.question, (all) => all.some((e) => e.kind === "tool" && e.status === "running" && /npm run build/.test(e.title)))),
  "gap-at-the-end": () => long(3, 3),
  long: () => long(150),
  "very-long": () => long(1250),
};
/** Of this check: name -> the chat it stands for. */
const names = new Map();
/** The rest, on the real stand. */
const real = {
  reset: async () => {
    if (frozen) await real.silent({ on: false });
    if (slow) await real.opening({ on: false });
    if (broken) await real.broken({ on: false });
    if (asks) await real.permissions({ ask: false });
    if (!alive) await agent(true);
    // The daemon holds a few further chats at most, and a working one stays open.
    for (const id of new Set([chat, ...names.values()])) await fetch(new URL(`/api/v1/chat-record/chats/${id}/cancel`, TO), { method: "POST", headers: head, body: JSON.stringify({ takeBack: true }) }).catch(() => {});
    names.clear();
    chat = JSON.parse(await stand("chat")).chat;
    return { chat };
  },
  prepare: async ({ name }) => {
    if (!PREPARED[name]) throw new NotHere(`chat "${name}"`);
    if (!names.has(name)) names.set(name, await PREPARED[name]());
    return { chat: names.get(name) };
  },
  look: async (said) => {
    const id = names.get(said.chat) ?? chat;
    const page = await call(`/api/v1/chat-record/chats/${id}/entries?limit=1000`);
    const heard = Number(await stand("heard", id));
    return { ...page, received: Array.from({ length: heard }, (_, i) => i) };
  },
  agent: (said) => agent(said.alive),
  /** Chats that lost entries on their way into the core: what a move of a session took
   *  away although nobody but the core has written there. */
  lost: async () => ({ lost: (await stand("psql", "select chat_id || ' at ' || at || ': ' || (counts->>'set_aside') || ' set aside' from chat_moves where direction = 'session' and coalesce((counts->>'set_aside')::int, 0) > 0 order by at")).split("\n").filter(Boolean) }),
  /** From its next start on omp asks before it runs a command, and nobody answers. */
  permissions: async ({ ask = true }) => {
    await stand("box", "permissions", ask ? "ask" : "yolo");
    await agent(false);
    await agent(true);
    asks = ask;
    return {};
  },
  /** The program of a further chat takes its time to start. */
  opening: async ({ on = true } = {}) => (await stand("box", "slow", on ? "8" : ""), (slow = on), {}),
  /** The agent's program cannot be started. */
  broken: async ({ on = true } = {}) => (await stand("box", "broken", on ? "yes" : ""), (broken = on), {}),
  /** Another device gives the chat a name. */
  rename: async ({ chat: name, title }) => {
    const said = await fetch(new URL(`/api/v1/chat-record/chats/${names.get(name) ?? chat}`, TO), { method: "PATCH", headers: head, body: JSON.stringify({ title }) });
    if (!said.ok) throw new Error(`rename: ${said.status} ${await said.text()}`);
    return {};
  },
  /** Said in the chat by somebody who is not the operator. */
  said: async ({ chat: name, origin, text }) => (await stand("box", "said", names.get(name) ?? chat, origin, text), {}),
  /** The agent is there and says nothing any more. */
  silent: async ({ on }) => (await stand("box", ...(on ? ["freeze", "all"] : ["thaw"])), (frozen = on), {}),
  /** The program under the daemon does not hear it any more: nobody can confirm a stop. */
  stopFails: async ({ on = true }) => (await stand("box", ...(on ? ["freeze", "omp"] : ["thaw"])), (frozen = on), {}),
  /** As many other chats of the agent work as it keeps open: the daemon has no place for one more. */
  fill: async () => {
    const count = 6; // DEFAULT_MAX_OPEN of acp_chat_pool.py
    for (let n = 0; n < count; n++) names.set(`busy${n}`, await fresh(`sleep, work number ${n + 1}`, (all) => all.some((e) => e.kind === "tool" && e.status === "running")));
    return { count, called: Array.from({ length: count }, (_, n) => `work number ${n + 1}`) };
  },
  /** Two files a message can name: one in the chat's folder, one outside of it. */
  files: async () => (await stand("box", "files"), {}),
  /** The build of the weather chat ends, and the agent goes on to its answer. */
  finish: async () => (await stand("box", "build", "fast"), {}),
};

const server = createServer(async (req, res) => {
  const cors = { "access-control-allow-origin": req.headers.origin ?? "*", "access-control-allow-credentials": "true", "access-control-allow-headers": "authorization,content-type", "access-control-allow-methods": "GET,POST,PUT,PATCH,DELETE", "access-control-expose-headers": "date" };
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const body = Buffer.concat(chunks);
  const json = (status, data) => (res.writeHead(status, { ...cors, "content-type": "application/json" }), res.end(JSON.stringify(data)));
  const own = /^\/__dev\/(\w+)/.exec(req.url)?.[1];
  if (own) {
    const said = body.length ? JSON.parse(body) : {};
    if (own === "reset") Object.assign(trouble, { down: false, delay: 0, faults: [], events: null });
    if (own === "save") return save(), json(200, {});
    if (control[own]) return json(200, (await control[own](said)) ?? {});
    if (STAND) {
      if (!real[own]) return json(501, { error: `the real stand has no "${own}"` });
      return real[own](said).then((r) => json(200, r), (e) => json(e instanceof NotHere ? 501 : 500, { error: e instanceof NotHere ? `the real stand has no ${e.message}` : String(e.stderr || e) }));
    }
  } else {
    if (trouble.down) return req.socket.destroy();
    if (req.method === "OPTIONS") return res.writeHead(204, cors).end();
    if (trouble.events && /\/events(\?|$)/.test(req.url)) return trouble.events === "refused" ? json(503, {}) : void res.writeHead(200, { ...cors, "content-type": "text/event-stream" }).flushHeaders();
    if (trouble.delay) await sleep(trouble.delay);
  }
  const line = `${req.method} ${req.url.replace(/^.*?\/chats\/[^/]+/, "")}`;
  const fault = own ? null : trouble.faults.find((f) => f.times > 0 && line.includes(f.match));
  if (fault) {
    fault.times--;
    if (!fault.dropAnswer) return json(fault.status, fault.reason ? { detail: { reason: fault.reason } } : { detail: "refused" });
  }
  const { host: _h, origin: _o, ...headers } = req.headers;
  const where = `${req.method} ${template(req.url)}`;
  if (!own && body.length && /json/.test(headers["content-type"] ?? "")) note(`> ${where}`, JSON.parse(body));
  const on = request(new URL(req.url, TO), { method: req.method, headers }, (back) => {
    // The page has gone before the answer came: there is no "close" to wait for any
    // more, and a stream would be counted and kept for ever.
    if (res.destroyed || res.closed) return back.destroy();
    // What was under way when the line was cut does not arrive either.
    if (!own && trouble.down) return back.destroy(), req.socket.destroy();
    if (fault?.dropAnswer) return back.resume().on("end", () => req.socket.destroy());
    const kept = Object.fromEntries(Object.entries(back.headers).filter(([k]) => !k.startsWith("access-control-")));
    res.writeHead(back.statusCode, { ...kept, ...cors });
    let text = "";
    const stream = /event-stream/.test(kept["content-type"] ?? "");
    if (stream) {
      // The answer, not its socket: a browser keeps that for its next request.
      open.add(res);
      res.on("close", () => open.delete(res));
    }
    back.on("data", (c) => {
      res.write(c);
      if (own || !/\/chat-record\//.test(where)) return;
      text += String(c).replaceAll("\r", ""); // the real server ends its lines with both
      for (let end; stream && (end = text.indexOf("\n\n")) >= 0; text = text.slice(end + 2)) {
        const frame = text.slice(0, end);
        const name = /^event: ?(.*)$/m.exec(frame)?.[1];
        const data = frame.split("\n").filter((l) => l.startsWith("data:")).map((l) => l.slice(5)).join("\n");
        if (!name || !data) continue;
        try {
          const d = JSON.parse(data);
          if (name === "entry") noteEntry("entry", d);
          else if (name === "live") (note("frame live", { parts: [] }), d.parts?.forEach((p) => noteEntry("live", p)));
          else note(name === "state" ? "state" : `frame ${name}`, d);
        } catch (err) {
          console.error("tap: could not note a frame of", where, String(err).slice(0, 120));
        }
      }
    });
    back.on("end", () => {
      res.end();
      if (own || stream) return;
      note(`< ${where}`, { status: String(back.statusCode) });
      if (/json/.test(kept["content-type"] ?? "") && text && /\/chat-record\//.test(where)) {
        // Only a look, and only at the record: the whole app comes through here.
        try {
          const d = JSON.parse(text);
          if (d && typeof d === "object" && d.state && d.entries) (note("state", d.state), delete d.state);
          noteBody(`< ${where} ${back.statusCode}`, d);
        } catch (err) {
          console.error("tap: could not note", where, String(err).slice(0, 120));
        }
      }
    });
    back.on("error", () => res.destroy());
    res.on("close", () => back.destroy());
  });
  on.on("error", () => req.socket.destroy());
  on.end(body);
});
server.listen(PORT, "127.0.0.1", () => console.log(`tap: 127.0.0.1:${PORT} -> ${TO.origin}${STAND ? " (real)" : ""}`));
for (const s of ["SIGINT", "SIGTERM"]) process.on(s, () => (save(), process.exit(0)));
