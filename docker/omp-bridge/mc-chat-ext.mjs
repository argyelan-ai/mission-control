// docker/omp-bridge/mc-chat-ext.mjs — tells the chat daemon under which entry
// id omp stored each message (ADR-117 §6.1, `native_ref`).
//
// WHY: that id is the only stable name of a message (the one on the ACP wire
// is new after every load), and it does not travel on the wire. The report is
// also the proof that omp has the operator's message.
//
// ONE function: after every message, one JSON line to the file descriptor
// MC_CHAT_REPORT_FD (a pipe of acp_client.py). The line holds the message
// itself too. Measured on omp 18.14.2: when a helper finishes after the reply
// has ended, omp starts the model again, and nothing of that turn reaches the
// wire — this line is then the only place its words exist outside omp.
//
// Loaded with `--hook`, next to guard-hook.mjs, for the chat only and only
// while the chat journal is on. Any failure here is silent: the chat goes on
// and the journal says that the ids are missing.

import { writeSync } from "node:fs";

const LIMIT = 128 * 1024; // characters per text, as in the journal
const LOOK_MS = [0, 5, 20, 100, 500]; // omp stores the message right after the event

const boot = Math.random().toString(36).slice(2, 10);
let runs = 0;

function send(line) {
  const fd = Number.parseInt(process.env.MC_CHAT_REPORT_FD || "", 10);
  if (!Number.isInteger(fd) || fd < 3) return;
  let data = Buffer.from(JSON.stringify(line) + "\n", "utf-8");
  while (data.length) data = data.subarray(writeSync(fd, data));
}

const cut = (text) => (text.length > LIMIT ? text.slice(0, LIMIT) : text);

function textOf(content, type, field) {
  if (typeof content === "string") return type === "text" ? content : "";
  return (Array.isArray(content) ? content : [])
    .filter((b) => b && b.type === type && typeof b[field] === "string")
    .map((b) => b[field]).join("");
}

// The stored entry of a message: omp keeps a copy, so it is found by what
// does not change — role and time.
function entryOf(session, message) {
  const entries = session.getEntries();
  for (let i = entries.length - 1; i >= 0; i--) {
    const e = entries[i];
    if (e.type === "message" ? e.message.role === message.role && e.message.timestamp === message.timestamp
      : e.type === "custom_message" && message.role === "custom" && e.customType === message.customType
        && Date.parse(e.timestamp) === message.timestamp) return e;
  }
  return null;
}

function report(session, run, message, entry) {
  const m = message, c = m.content, u = m.usage;
  send({
    type: "message", session: session.getSessionId(), run, id: entry.id, parent: entry.parentId ?? null,
    at: m.timestamp, role: m.role, text: cut(textOf(c, "text", "text")),
    ...(m.role === "assistant" && {
      thought: cut(textOf(c, "thinking", "thinking")), stop: m.stopReason, error: m.errorMessage,
      calls: (Array.isArray(c) ? c : []).filter((b) => b && b.type === "toolCall")
        .map((b) => ({ id: b.id, name: b.name, input: b.arguments })),
      usage: u && { input: u.input, output: u.output, cache_read: u.cacheRead, cache_write: u.cacheWrite },
    }),
    ...(m.role === "toolResult" && { call: m.toolCallId, tool: m.toolName, failed: Boolean(m.isError) }),
    ...(m.role === "custom" && { custom: m.customType }),
  });
}

export default function mcChatExtension(api) {
  // The runs of a sub-agent are counted by its own instance of this function.
  let run = `${boot}-${++runs}`;
  let queue = Promise.resolve(); // reports leave in the order of the messages
  api.on("agent_start", () => { run = `${boot}-${++runs}`; });
  api.on("message_end", (event, ctx) => {
    const message = event && event.message, mine = run, session = ctx && ctx.sessionManager;
    if (!message || !session) return undefined;
    queue = queue.then(async () => {
      try {
        for (const ms of LOOK_MS) {
          await new Promise((done) => setTimeout(done, ms));
          const entry = entryOf(session, message);
          if (entry) return report(session, mine, message, entry);
        }
      } catch (_e) { /* never the chat's problem */ }
      return undefined;
    });
    return undefined;
  });
}
