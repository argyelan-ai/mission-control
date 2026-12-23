// docker/omp-bridge/mc-chat-ext.mjs — tells the chat daemon under which entry
// id omp stored each message (ADR-117 §6.1, `native_ref`).
//
// WHY: that id is the only stable name of a message (the one on the ACP wire
// is new after every load), and it does not travel on the wire. The report is
// also the proof that omp has the operator's message.
//
// ONE function: for everything omp stores in the conversation (a message, a
// compaction of the context), one JSON line to the file descriptor
// MC_CHAT_REPORT_FD (a pipe of acp_client.py). The line holds the message
// itself too. Measured on omp 18.14.2: when a helper finishes after the reply
// has ended, omp starts the model again, and nothing of that turn reaches the
// wire — this line is then the only place its words exist outside omp.
//
// And one thing it does not store: while the model writes the input of a step,
// how much of it there is, at most once a second. omp announces a step only
// when its input is complete, and a long file takes a model most of a minute.
//
// Loaded with `--hook`, next to guard-hook.mjs, for the chat only and only
// while the chat journal is on. Any failure here is silent: the chat goes on
// and the journal says that the ids are missing.

import { writeSync } from "node:fs";
import { basename, isAbsolute, relative, resolve } from "node:path";

const LIMIT = 128 * 1024; // characters per text, as in the journal
const LOOK_MS = [0, 5, 20, 100, 500]; // omp stores the message right after the event

const WRITING_MS = 1000;

const boot = Math.random().toString(36).slice(2, 10);
let runs = 0;

function send(line) {
  const fd = Number.parseInt(process.env.MC_CHAT_REPORT_FD || "", 10);
  if (!Number.isInteger(fd) || fd < 3) return;
  let data = Buffer.from(JSON.stringify(line) + "\n", "utf-8");
  while (data.length) data = data.subarray(writeSync(fd, data));
}

const cut = (text) => (text.length > LIMIT ? text.slice(0, LIMIT) : text);

// omp's own table (18.14.2, the one behind `kind` on the ACP wire): a run that
// is not on the wire has only the name.
const KINDS = { read: "read", write: "edit", edit: "edit", delete: "delete", move: "move", bash: "execute",
  shell: "execute", exec: "execute", eval: "execute", grep: "search", glob: "search", ast_grep: "search",
  web_search: "fetch", todo: "think" };

// What a tool or a job says about itself, when it is not huge.
function small(details) {
  try { const s = JSON.stringify(details); return s && s.length <= LIMIT ? details : undefined; } catch (_e) { return undefined; }
}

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

// Files omp reads along with a message (`@name`): the name and the number of
// lines, never the content. Of a file outside the chat's folder no path.
function filesOf(files, cwd) {
  return (Array.isArray(files) ? files : []).filter((f) => f && typeof f.path === "string").slice(0, 100).map((f) => {
    const inside = relative(cwd, resolve(cwd, f.path));
    const out = f.path.startsWith("~") || !inside || inside.startsWith("..") || isAbsolute(inside);
    return { name: out ? basename(f.path) : inside, ...(Number.isInteger(f.lineCount) && { lines: f.lineCount }) };
  });
}

function report(session, run, message, entry, cwd) {
  const m = message, c = m.content, u = m.usage;
  send({
    type: "message", session: session.getSessionId(), run, id: entry.id, parent: entry.parentId ?? null,
    at: m.timestamp, role: m.role, text: cut(textOf(c, "text", "text")),
    chars: textOf(c, "text", "text").length,
    ...(m.role === "assistant" && {
      thought: cut(textOf(c, "thinking", "thinking")), stop: m.stopReason, error: m.errorMessage,
      calls: (Array.isArray(c) ? c : []).filter((b) => b && b.type === "toolCall")
        .map((b) => ({ id: b.id, name: b.name, kind: KINDS[b.name] || "other", input: b.arguments })),
      model: m.provider && m.model ? `${m.provider}/${m.model}` : m.model, duration_ms: m.duration && Math.round(m.duration),
      usage: u && { input: u.input, output: u.output, cache_read: u.cacheRead, cache_write: u.cacheWrite },
    }),
    ...(m.role === "toolResult" && { call: m.toolCallId, tool: m.toolName, failed: Boolean(m.isError),
      details: small(m.details) }),
    ...(m.role === "fileMention" && { files: filesOf(m.files, cwd) }),
    // `hidden`: words for the model alone. `by`: who caused it ("user": a skill the operator called).
    ...(m.role === "custom" && { custom: m.customType, details: small(m.details),
      ...(m.display === false && { hidden: true }), ...(m.attribution && { by: m.attribution }) }),
  });
}

function reportCompaction(session, e) {
  send({ type: "compaction", session: session.getSessionId(), id: e.id, parent: e.parentId ?? null,
    at: Date.parse(e.timestamp), first_kept: e.firstKeptEntryId, tokens_before: e.tokensBefore,
    tokens_after: e.tokensAfter, method: e.method, summary: cut(e.shortSummary || "") });
}

export default function mcChatExtension(api) {
  // The runs of a sub-agent are counted by its own instance of this function.
  let run = `${boot}-${++runs}`;
  let queue = Promise.resolve(); // reports leave in the order of the messages
  let status; // HTTP status of the last attempt that failed
  api.on("agent_start", () => { run = `${boot}-${++runs}`; });
  api.on("message_end", (event, ctx) => {
    const message = event && event.message, mine = run, session = ctx && ctx.sessionManager;
    if (!message || !session) return undefined;
    if (message.role === "assistant") status = message.errorStatus;
    queue = queue.then(async () => {
      try {
        for (const ms of LOOK_MS) {
          await new Promise((done) => setTimeout(done, ms));
          const entry = entryOf(session, message);
          if (entry) return report(session, mine, message, entry, ctx.cwd || process.cwd());
        }
      } catch (_e) { /* never the chat's problem */ }
      return undefined;
    });
    return undefined;
  });
  // For every piece of the answer, so it must cost nothing: 8,000 pieces took
  // omp 0.02 s longer (measured, 18.14.2).
  let writing = null;
  api.on("message_update", (event, ctx) => {
    try {
      const piece = event && event.assistantMessageEvent, now = Date.now();
      if (!piece || typeof piece.type !== "string" || !piece.type.startsWith("toolcall_")) return undefined;
      if (piece.type === "toolcall_start") writing = { index: piece.contentIndex, chars: 0, told: now };
      if (!writing || writing.index !== piece.contentIndex) return undefined;
      if (typeof piece.delta === "string") writing.chars += piece.delta.length;
      if (piece.type === "toolcall_end") writing = null;
      else if (now - writing.told >= WRITING_MS) {
        writing.told = now;
        const step = event.message.content[piece.contentIndex], path = step.arguments && step.arguments.path;
        send({ type: "writing", session: ctx.sessionManager.getSessionId(), run, call: step.id, tool: step.name, chars: writing.chars,
          ...(typeof path === "string" && { path: path.slice(0, 1000).replace(/[\ud800-\udbff]$/, "") }) });
      }
    } catch (_e) { /* never the chat's problem */ }
    return undefined;
  });
  // omp asks the model again by itself. Nothing of that is on the wire.
  api.on("auto_retry_start", (event, ctx) => {
    const session = ctx && ctx.sessionManager;
    try {
      if (event && session) send({ type: "retry", session: session.getSessionId(), attempt: event.attempt, max: event.maxAttempts, status });
    } catch (_e) { /* never the chat's problem */ }
    return undefined;
  });
  api.on("session_compact", (event, ctx) => {
    const entry = event && event.compactionEntry, session = ctx && ctx.sessionManager;
    if (entry && session) queue = queue.then(() => { try { reportCompaction(session, entry); } catch (_e) { /* as above */ } });
    return undefined;
  });
}
