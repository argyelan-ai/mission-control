# The chat journal — format and reading rules

The contract between an adapter that writes a journal and the one ingester
that reads it (ADR-117 §6). Writer today: the ACP chat daemon
(`docker/omp-bridge/chat_journal.py`, `acp_journal_mapper.py`). The ingester
is built against this text, not against the writer's code.

Format **1**. A reader ignores line types and fields it does not know. A
change that breaks this rule raises `format` in the `opened` line.

## Files

In the session folder of the harness, under MC's own `.mc/` (where the
harness never looks):

| File | What |
|---|---|
| `.mc/journal/<native session id>.jsonl` | the journal: append-only, one file per native session, never rotated |
| `.mc/journal/<native session id>.open.json` | what is not finished yet; there only while something is open; replaced as a whole. **Never the record**, only for the live view |
| `.mc/media/<sha256>.<ext>` | pictures of tools, named by a journal line. The folder keeps the newest 200: copy a picture when you read its line |
| `.mc/locks/<native session id>.<number>.json` | which process has the session open (`chat_session_lock.py`); nothing for a reader |
| `.mc/wire/*.ndjson` | raw recording of a test chat; nothing for a reader |

Off by default. `OMP_ACP_CHAT_JOURNAL=1` in the environment of the chat
daemon switches on the journal, the message-id extension, the session lock and
resuming without a replay, together.

## Lines

UTF-8, one JSON object per line, at most 1 MiB, ended by `\n`. A line is there
completely or not at all: **bytes after the last `\n` are no line yet** — do not
consume them, they may be cut off again.

Every line has:

| Field | Meaning |
|---|---|
| `n` | 1, 2, 3 … without a hole, also across restarts of the writer |
| `at` | when the line was made (UTC, milliseconds) |
| `type` | see below |
| `cut` | only when texts were shortened to fit the line: their paths |

Lines that belong to a turn carry `turn`. `null` means "between turns".

### `ts` is the place, `at` is not

Lines that become something visible carry `ts`: the moment the thing **began**.
Within one journal no two `ts` are equal and a thing that began later has the
larger one, also after a restart or when the clock was set back. The line itself
comes when the thing is finished, so lines are **not** in the order of the chat.
Order entries by `(ts, n)`.

A key can come several times. The **last** line of a key has the content; the
place is the `ts` of its **first** line (`chat_events.ts` never changes).

### Session

```json
{"n":1,"at":"…","type":"opened","format":1,"session":"01a2…","chat":null,"via":"new_session",
 "previous":"0199…","boot":"5f0c…","harness":{"id":"omp","name":"omp","version":"18.14.2"},
 "copy":{"file":"2026-12-22T14-33-45_01a2….jsonl","bytes":213}}
{"type":"closed","reason":"new_session","next":"01a3…"}
```

- `opened` is the first line, and comes again each time a process opens the
  session. **`copy.bytes` is where the old copy (`.mc/<file>`) ends and the
  journal begins**: a reader that takes the session over from there reads the
  old copy up to that byte and no further.
- `chat`: MC's chat id of a further chat, `null` for the agent's own chat. A hint:
  which chat a session belongs to is decided by MC's own binding.
- `via`: `new_session` · `pointer` · `state` · `mc` · `restart` · `switch` ·
  `model_change` · `load_failed` · `open_failed`. `previous`: the session this
  one replaced.
- `closed`: the chat went on in `next`, or the daemon ended (`shutdown`). A
  daemon that was killed writes none. The session can be opened again.

### Messages somebody sent

```json
{"type":"message","id":"m-17","status":"accepted","attempt":1,"origin":"operator","queued":true,"text":"…"}
{"type":"message","id":"m-17","status":"withdrawn"}
```

`accepted` — the daemon has it; with `queued` it waits behind a running turn. Then
either a `turn_started` names it, or it ends as `withdrawn`, `lost` (a restart
dropped it) or `moved` (accepted again in the next session's journal). It is **no
entry yet**: that comes when its turn starts, because that is its place in the
chat. A message sent without an id gets one that begins with `local-`.

### Turns

```json
{"type":"turn_started","turn":"t-9c…","trigger":"message","message":"m-17","attempt":1,
 "model":"mc-openai/x","effort":"high","ts":"…"}
{"type":"turn_started","turn":"t-a1…","trigger":"harness","message":null,
 "cause":{"kind":"async-result","text":"…","native_ref":"824be6a8"},"model":"…","effort":"…","ts":"…"}
{"type":"turn_ended","turn":"t-9c…","reason":"completed","stop_reason":"end_turn","by":"harness","ts":"…",
 "usage":{"input":1200,"output":40,"cache_read":0,"cache_write":0},
 "context":{"used":9639,"size":1048576},"cost":null,"copy_bytes":4711}
```

- `trigger: "harness"`: nobody sent anything, the harness began by itself (a
  sub-agent finished after the reply had ended). It can overlap with a turn of
  trigger `message`; every other two turns follow each other.
- `reason`: `completed` · `cancelled` · `error` · `interrupted` (the process that
  worked on it is gone). `code` / `detail` say more; `stop_reason` is the harness's own
  word. **`cancelled` is written only after it was confirmed that nothing the turn
  started works on**; when that failed: `error` with code `stop_incomplete`.
  `background`: how it was ended (`jobs`, `process`).
- `by`: who saw the end: `harness`, `adapter`, or `next_start` — a daemon that
  found the turn open and closed it, in this journal, whatever became of the
  session.
- Every turn gets its end; one without is running. While one runs, an `alive` line
  comes at least every 30 s. A turn without an end and without any line for
  several times that long belongs to a daemon that is gone and has not come back.
- `copy_bytes`: the size of the old copy at the turn's end. With `opened.copy` it
  shows a stretch the journal does not have because it was switched off.

### Entries

```json
{"type":"entry","turn":"t-9c…","key":"e:t-9c…:3","kind":"message","ts":"…","native_ref":"ee8e55f3",
 "data":{"role":"assistant","text":"…"}}
```

`data` is always whole, never a difference. Text that still grows is never here.

| `kind` | `key` | `data` |
|---|---|---|
| `message` | `msg:<message id>` | `role: "user"`, `text`, `origin` (`operator` · `task` · `nudge` · `handoff` · `null` unknown), `message` |
| `message` | `e:<turn>:<k>` | `role: "assistant"`, `text` |
| `thinking` | `e:<turn>:<k>` | `text`, `duration_ms` |
| `tool` | `tool:<turn>:<call id>` | see below |
| `plan` | `e:<turn>:<k>` | `items: [{content, status, priority}]`, the whole list each time |
| `error`, `notice` | `e:<turn>:<k>` or `card:<id>` | `code`, `text` (English), `data` (values for the card; `retryText` = offer to send again) |

Next to a `text`: `chars` = its full length when the middle was cut out (over
128 Ki characters); `incomplete: true` = the process ended while it was being written, and
the harness does not know this text after a restart.

**`tool`**: `status`, `name` (the harness's own), `title`, `call`, `input`, `result`
(text, `null` until there is some), `result_chars` when cut (over 64 Ki), `locations`, `ended_at`,
and where present `diffs` (`{path, oldText, newText, truncated?}`), `images` (`{sha256, mime,
bytes, file}`), `helpers` (sub-agents: `{id, agent, status, task, model, effort, tools, tokens,
duration_ms, doing}`).

`status`: `running` → `done` · `failed` · `stopped` · `unfinished` (its turn ended without an end
of the step). **The last line counts: `running` can come after `done`** (a sub-agent's step says
"done" right after its start) and then the step runs again, although the earlier line had a result.
No line of a step comes after its turn's end.

### `native_ref`: the harness's own id

The id under which the harness stored the message; stable across load, fork and rewind.
It is in the entry when it was known in time. Otherwise, and for every message, a line says it:

```json
{"type":"ref","turn":"t-9c…","keys":["e:t-9c…:2","tool:t-9c…:call_1"],"native_ref":"e5b2f024",
 "native_parent":"3fe230b7","role":"assistant"}
```

- One message of the harness can be several entries (thinking, text, steps): `keys`. Set
  `native_ref` on them. `keys` can be empty (a message with nothing to show).
- `role: "user"`: **the harness has the operator's message** — the confirmation of
  ADR-117 §5.2.
- `role: "toolResult"`: the id of the stored result of the step in `keys`. The step keeps the id
  of the message that called it.
- When the ids do not come, the chat goes on and `state` says `native_ids: "missing"`. An entry
  without a `native_ref` offers no fork and no rewind.

### Requests

```json
{"type":"request_opened","key":"req:el-3f…","turn":"t-9c…","request":"question","ts":"…",
 "data":{"message":"…","schema":{…},"plan_approval":false}}
{"type":"request_opened","key":"req:perm:t-9c…:call_1","turn":"t-9c…","request":"permission","ts":"…",
 "data":{"title":"$ ls","tool_kind":"execute","call":"call_1","input":{…},"choices":[{"id","name","kind"}],"auto":true}}
{"type":"request_closed","key":"req:el-3f…","turn":"t-9c…","status":"answered","answer":{"q0":"Red"},"reason":null,"ts":"…"}
```

`status`: `answered` · `declined` · `cancelled` · `expired`. A chat needs the operator exactly while a
request without `auto` is open. `auto: true`: a rule answers at once, nobody is asked. No request stays
open after its turn's end.

### State

```json
{"type":"state","model":"mc-openai/x","effort":"high","mode":"default","title":"…","options":[…],"commands":[…]}
```

**Only what changed**; a field that is not there is as before. After every `opened` a full set
follows. `options` are the harness's settings with their choices, `commands` its slash commands,
`native_ids` is `ok` or `missing` (with `native_ids_reason`). The context reading is on
`turn_ended`.

### `gap`

```json
{"type":"gap","reason":"not_written","lost":12}
```

The writer knows that something is missing here: `not_written` — the disk took no lines for
so long that `lost` events were dropped; `error` — the writer failed at an event; `changed_outside` — somebody else changed the file.

## What a reader has to do

1. Remember the byte offset behind the last line consumed, and its `n`. Offsets are **bytes**.
2. A line with an `n` it already has: skip it.
3. The record of the session is **incomplete**, and must say so, when `n` jumps, on a `gap`, on a
   complete line that is no JSON, when the file is shorter than the offset, or when the first line is not
   `opened`. Go on reading after it.
4. Upsert `entry` and requests by `key`, set `turn` and `native_ref`; take the last content, keep the
   first `ts`. For `tool` do **not** keep an older result against a newer `running` line.
   (`chat_core/write.py` does that today for the old writers; the ingester needs it off.)
5. A key is unique in the chat, not only in the session. `msg:<id>` comes again when a message is
   sent again: same bubble, `attempt` counts up in `turn_started`.

## The open state

`<session>.open.json`: `format`, `session`, `n` (the journal's last line when it was written), `at`,
`chat`, and in `prompt` / `own` the open turns: `text` and `thought` (each `{key, ts, text}`, whole, growing),
`tools` (call id → `{key, ts, data}` with the output so far). Written at most every 250 ms while text grows.
A `key` here is the key the entry will have. Everything else in it belongs to the writer.
It is what a client that connects in the middle of an answer is shown at once.
