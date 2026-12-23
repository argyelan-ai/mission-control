// The chat extension against a stand-in for omp: what it reports, when, and
// that no failure of its own ever reaches omp. Run by test_acp_chat_journal.py.
import { openSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import extension from "../mc-chat-ext.mjs";

const file = join(tmpdir(), `mc-chat-ext-${process.pid}.jsonl`);
writeFileSync(file, "");
process.env.MC_CHAT_REPORT_FD = String(openSync(file, "a"));
const reports = () => readFileSync(file, "utf-8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let failed = 0;
const check = (what, ok) => { console.log(`${ok ? "ok  " : "FAIL"} ${what}`); if (!ok) failed += 1; };

const handlers = {};
extension({ on: (name, fn) => { handlers[name] = fn; } });
const entries = [];
const ctx = { sessionManager: { getSessionId: () => "s1", getEntries: () => entries } };
const store = (id, message, parentId = null, wait = 0) =>
  setTimeout(() => entries.push({ type: "message", id, parentId, message: { ...message } }), wait);

check("listens to what omp stores, that it asks the model again, and to the pieces of an answer",
  Object.keys(handlers).sort().join() === "agent_start,auto_retry_start,message_end,message_update,session_compact");
handlers.agent_start({}, ctx);
const user = { role: "user", timestamp: 1, content: "hi" };
const reply = { role: "assistant", timestamp: 2, stopReason: "toolUse", usage: { input: 3, output: 4 },
  content: [{ type: "thinking", thinking: "hm" }, { type: "text", text: "a" }, { type: "text", text: "b" },
    { type: "toolCall", id: "c1", name: "bash", arguments: { command: "ls" } }] };
const result = { role: "toolResult", timestamp: 3, toolCallId: "c1", toolName: "bash", isError: true, details: { exitCode: 3 },
  content: [{ type: "text", text: "no" }, { type: "image", data: "AAAA" }] };
check("a handler answers nothing, so omp changes nothing", handlers.message_end({ message: user }, ctx) === undefined);
store("u1", user, null, 60); // stored later than the next one: the order stays
handlers.message_end({ message: reply }, ctx);
store("a1", reply, "u1");
handlers.message_end({ message: result }, ctx);
store("t1", result, "a1");
await sleep(400);
const [u, a, t] = reports();
check("one report per message, in the order of the messages", reports().map((r) => r.id).join() === "u1,a1,t1");
check("the user's message", u.role === "user" && u.text === "hi" && u.session === "s1" && u.parent === null);
check("the reply", a.text === "ab" && a.thought === "hm" && a.stop === "toolUse" && a.parent === "u1"
  && a.calls[0].id === "c1" && a.calls[0].input.command === "ls" && a.usage.output === 4 && a.calls[0].kind === "execute" && a.at === 2);
check("the result, without the picture", t.call === "c1" && t.failed === true && t.text === "no" && t.details.exitCode === 3
  && !JSON.stringify(t).includes("AAAA"));
check("all of one run", new Set([u.run, a.run, t.run]).size === 1);

handlers.agent_start({}, ctx);
const notice = { role: "custom", customType: "async-result", timestamp: 1000, content: "job done" };
entries.push({ type: "custom_message", id: "n1", parentId: "t1", customType: "async-result",
  timestamp: new Date(1000).toISOString() });
handlers.message_end({ message: notice }, ctx);
await sleep(50);
const n = reports()[3];
check("a job's notice names itself and its new run", n.id === "n1" && n.custom === "async-result"
  && n.text === "job done" && n.run !== u.run && !("hidden" in n) && !("by" in n));
entries.push({ type: "custom_message", id: "h1", parentId: "n1", customType: "plan-mode-context", timestamp: new Date(1500).toISOString() });
handlers.message_end({ message: { role: "custom", customType: "plan-mode-context", timestamp: 1500, content: "x", display: false,
  attribution: "agent" } }, ctx);
await sleep(50);
check("words for the model alone say so, and who caused them", reports()[4].hidden === true && reports()[4].by === "agent");

handlers.session_compact({ compactionEntry: { type: "compaction", id: "k1", parentId: "t1", timestamp: new Date(2000).toISOString(),
  firstKeptEntryId: "a1", tokensBefore: 900, tokensAfter: 100, method: "snapcompact", shortSummary: "short",
  summary: "THE WHOLE", preserveData: { frames: ["AAAA"] } } }, ctx);
await sleep(20);
const k = reports()[5];
check("a compaction, without its pictures and the whole summary", k.type === "compaction" && k.id === "k1" && k.at === 2000
  && k.first_kept === "a1" && k.tokens_before === 900 && k.tokens_after === 100 && k.summary === "short"
  && !JSON.stringify(k).includes("AAAA") && !JSON.stringify(k).includes("THE WHOLE"));

// Files omp reads along with a message: their names, never what is in them.
const mention = { role: "fileMention", timestamp: 5, files: [
  { path: "sub/notes.txt", content: "SECRET", lineCount: 2 }, { path: "/work/chat/in.md", content: "SECRET", lineCount: 1 },
  { path: "/home/somebody/far.txt", content: "SECRET", lineCount: 9 }, { path: "../up/near.txt", content: "SECRET" },
  { path: "~/private/key.pem", content: "SECRET", lineCount: 3 }, { path: "/work/chat-other/x.txt", lineCount: "7" }, { path: 5 }, null] };
store("f1", mention, "u1");
handlers.message_end({ message: mention }, { ...ctx, cwd: "/work/chat" });
await sleep(60);
const f = reports().at(-1);
check("files are named, with their lines", JSON.stringify(f.files) === JSON.stringify([
  { name: "sub/notes.txt", lines: 2 }, { name: "in.md", lines: 1 }, { name: "far.txt", lines: 9 }, { name: "near.txt" },
  { name: "key.pem", lines: 3 }, { name: "x.txt" }]) && f.role === "fileMention" && f.text === "");
check("no content and no path from outside the chat's folder", !/SECRET|somebody|private|chat-other|\.\./.test(JSON.stringify(f)));

handlers.message_end({ message: { role: "assistant", timestamp: 9, stopReason: "error", errorStatus: 429, content: [] } }, ctx);
check("it may ask again without a word", handlers.auto_retry_start({ attempt: 2, maxAttempts: 10, delayMs: 5 }, ctx) === undefined);
check("and then says which try it is, and what the last one got",
  JSON.stringify(reports().at(-1)) === JSON.stringify({ type: "retry", session: "s1", attempt: 2, max: 10, status: 429 }));

handlers.session_compact(undefined, ctx);
handlers.session_compact({ compactionEntry: { id: "k2", timestamp: "x" } }, {});
handlers.message_end({}, ctx);
handlers.message_end(undefined, undefined);
handlers.message_end({ message: user }, { sessionManager: { getEntries() { throw new Error("gone"); } } });
handlers.message_end({ message: { role: "user", timestamp: 77 } }, ctx); // never stored
{
  const real = Date.now, before = reports().length;
  let now = 5_000_000;
  Date.now = () => now;
  const step = { type: "toolCall", id: "w1", name: "write", arguments: {} };
  const message = { role: "assistant", content: [{ type: "text", text: "secret words" }, step] };
  const piece = (type, delta, more = {}) =>
    handlers.message_update({ message, assistantMessageEvent: { type, contentIndex: 1, delta, ...more } }, ctx);
  check("a piece is answered with nothing", piece("toolcall_start") === undefined);
  for (let i = 0; i < 500; i++) { now += 1; piece("toolcall_delta", "abcde"); }
  check("nothing in the first second", reports().length === before);
  step.arguments = { path: "big.txt", content: "secret words" };
  for (let i = 0; i < 2500; i++) { now += 1; piece("toolcall_delta", "abcde"); }
  const said = reports().slice(before);
  check("then once a second: which step, which file, how much, and nothing of what",
    said.length === 3 && said.every((r) => r.type === "writing" && r.call === "w1" && r.tool === "write" && r.path === "big.txt"
      && r.session === "s1" && !JSON.stringify(r).includes("secret")) && said.map((r) => r.chars).join() === "5000,10000,15000");
  handlers.message_update({ message, assistantMessageEvent: { type: "text_delta", contentIndex: 0, delta: "x" } }, ctx);
  piece("toolcall_end"); now += 5000; piece("toolcall_delta", "late");
  check("nothing when it is complete, nor for text", reports().length === before + 3);
  piece("toolcall_start"); now += 1500; step.arguments = undefined; piece("toolcall_delta", "abc");
  const nameless = reports().at(-1);
  check("no file name while there is none", nameless.chars === 3 && !("path" in nameless));
  const odd = reports().length, dead = { type: "toolcall_delta", contentIndex: 1, delta: "abc" };
  let thrown = 0;
  for (const [event, where] of [[{}, ctx], [undefined, ctx], [{ message, assistantMessageEvent: dead }, {}], [{ message, assistantMessageEvent: dead }, undefined],
    [{ assistantMessageEvent: dead }, ctx], [{ message: { content: [] }, assistantMessageEvent: dead }, ctx]]) {
    now += 1500; // time for a report each
    try { handlers.message_update(event, where); } catch (_e) { thrown++; }
  }
  check("something odd never reaches omp, and nothing is said of it", thrown === 0 && reports().length === odd);
  now += 1500; step.arguments = { path: "x".repeat(999) + "\u{1F600}" + "y".repeat(50) }; piece("toolcall_delta", "abc");
  check("and it goes on afterwards; a long path is not cut inside a sign", reports().length === odd + 1 && reports().at(-1).path === "x".repeat(999));
  Date.now = real;
}
const count = reports().length;
process.env.MC_CHAT_REPORT_FD = "999";
handlers.message_end({ message: user }, ctx);
await sleep(900);
check("no failure leaves the extension, and none is reported as a message", reports().length === count);
console.log(failed ? "FAILED" : "ALL PASS");
process.exit(failed ? 1 : 0);
