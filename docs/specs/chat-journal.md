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
| `.mc/journal/<native session id>.missing` | empty; there while lines wait for a disk that takes none. For the writer's next start, see "What a full disk leaves" |
| `.mc/media/<sha256>.<ext>` | pictures of tools, named by a journal line. The folder keeps the newest 200: copy a picture when you read its line |
| `.mc/locks/<native session id>.<number>.json` | which process has the session open (`chat_session_lock.py`); nothing for a reader |
| `.mc/wire/*.ndjson` | raw recording of a test chat; nothing for a reader |

Journal and open state can be read by every user of the machine (`0644`), like the transcript beside
them: on Linux the reader is another user than the writer. The recording cannot (`0600`).

Off by default. `OMP_ACP_CHAT_JOURNAL=1` in the environment of the chat
daemon switches on the journal, the message-id extension, the session lock and
resuming without a replay, together. How it gets there, and what it does together with the
backend's switch: `docs/setup/chat-core.md`.

## Lines

UTF-8, one JSON object per line, at most 1 MiB, ended by `\n`. A line is there
completely or not at all: **bytes after the last `\n` are no line yet** — do not
consume them, they may be cut off again.

Every line has:

| Field | Meaning |
|---|---|
| `n` | 1, 2, 3 … without a hole, also across restarts of the writer |
| `at` | when the line was written, by the clock (UTC, milliseconds) |
| `type` | see below |
| `cut` | only when texts or lists were shortened to fit the line: their paths |
| `replaced` | only when the event could not be written at all (too long without anything to shorten, or no JSON): why. What is there says which entry it was; its content is lost |

Lines that belong to a turn carry `turn`. `null` means "between turns".

### `ts` is the place in the chat

Lines that become something visible carry `ts`: the moment the thing **began**. The
line itself comes when the thing is finished, so lines are **not** in the order of the
chat. Order by `(ts, n)`; within one journal no two things have the same `ts`.

A thing that began later has the larger `ts`, also after a restart, when the clock was set
back, and **from one session of a chat to its next**: a new journal goes on behind the last
`ts` of the chat's newest one. For that the writer moves `ts` where it must:

- **Shown to a person is `began` if the line has it, else `ts`.** `began` is there when the two
  are more than a second apart.
- After a clock that was far ahead every new `ts` stands one millisecond behind the last one
  until the real time has caught up. The order stays right, `began` has the real time.
- Rows that MC itself puts into a chat (switches, cards) must respect it too: a `ts` from the
  clock alone could land before all of these. Take the larger of the clock and the chat's
  last `ts` + 1 ms.

A key can come several times. The **last** line of a key has the content; the
place is the `ts` of its **first** line (`chat_events.ts` never changes).

### Session

```json
{"n":1,"at":"…","type":"opened","format":1,"session":"01a2…","chat":null,"via":"new_session",
 "previous":"0199…","boot":"5f0c…","harness":{"id":"omp","name":"omp","version":"18.14.2"},
 "copy":{"file":"2026-12-22T14-33-45_01a2….jsonl","bytes":213}}
{"type":"closed","reason":"new_session","next":"01a3…"}
```

- `opened` comes each time a process opens the session, behind the lines with which that start closes
  what the last process left open. It is always the first line of the file: a file that begins with
  anything else has lost its beginning (rule 3).
  **`copy.bytes` is where the old copy (`.mc/<file>`) ends and the
  journal begins**: a reader that takes the session over from there reads the
  old copy up to that byte and no further.
- `chat`: MC's chat id of a further chat, `null` for the agent's own chat. It
  binds nothing: which chat a session belongs to is decided by MC's own binding. A name MC has
  not bound yet only says that the binding is still to come: nothing is read until it is there,
  or until it is clear that it does not come (the chat has another session, or the agent has said
  nothing for ten minutes). Then the session is the agent's own chat's, and the comparison says why.
- `previous`: the session this one replaced.
- `closed`: the chat went on in `next`, or the daemon ended. A
  daemon that was killed writes none. The session can be opened again.

### Messages somebody sent

```json
{"type":"message","id":"m-17","status":"accepted","attempt":1,"origin":"operator","queued":true,"text":"…"}
{"type":"message","id":"m-17","status":"withdrawn"}
```

`accepted` — the daemon has it; with `queued` it waits behind a running turn. Then
either a `turn_started` names it, or it ends as `withdrawn`, `lost` (a restart
dropped it, or, with `"reason":"cancelled"`, somebody else's Stop did) or `moved` (accepted again in the next session's journal). A lost one can be taken back
later: then `withdrawn` follows `lost`. `withdrawn` can come for an id you never saw accepted (taken back
before the session was open), and more than once. It is **no
entry yet**: that comes when its turn starts, because that is its place in the
chat. A message sent without an id gets one that begins with `local-`.

**Sent again** (after `lost`, or after its turn broke off) a message keeps its id: `attempt` counts up
in `accepted` and `turn_started`, and `msg:<id>` comes a second time. It is the same bubble. It
**stays at its first place**; its `turn` is the new one, and of several native ids the **last**
`ref` counts, because the harness holds the message once more under that one.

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

- `trigger: "harness"`: nobody sent anything, the harness began by itself. `cause` is what it began
  with, a sub-agent that finished after the reply had ended. **One cause, one turn**: when
  the next helper finishes meanwhile, its report is a turn of its own. `cause: null`: it said
  something nobody asked for and gave no reason. Such a turn can overlap with a turn of trigger `message`; every
  other two turns follow each other. A helper that finishes while a reply is still being written
  belongs to that reply: the harness answers both with one end.
  A harness also puts **notes for the model alone** into its session, often before the message itself and in the same run (omp: plan
  mode, a goal, an approved plan, tools that came or went). Alone they begin no turn, they are no
  entry, and they have a `ref` without `keys`. They are the `cause` only of a turn that nothing else explains. A skill the operator
  calls (`/skill:…`) is his message, although the harness stores the skill in its place.
- Every turn that Stop ends is followed by the line `stopped` (below).
- `code` / `detail` say more; `stop_reason` is the harness's own
  word. **`cancelled` is written only after it was confirmed that nothing the turn
  started works on**; when that failed: `error` with code `stop_incomplete`.
  `background`: how it was ended (`jobs`, `process`).
- `by`: who saw the end: `harness`, `adapter`, or `next_start` — a daemon that
  found the turn open and closed it, in this journal, whatever became of the
  session.
- Every turn gets its end; one without is running. While one runs, an `alive` line
  comes at least every 30 s. A turn without an end and without any line for
  several times that long belongs to a daemon that is gone and has not come back.
- **A `turn_ended` whose `turn_started` you never saw** stands behind lost lines (a `gap`, a
  damaged file): show it as a turn with an unknown beginning. Its entries may be missing.
- `copy_bytes`: the size of the old copy at the turn's end. With `opened.copy` it
  shows a stretch the journal does not have because it was switched off.

### Stop

```json
{"type":"stopped","turn":"t-9c…","confirmed":true,"background":"jobs"}
```

One line for every Stop that was pressed, when it is settled: behind the turn's end and the `helper` lines
of what it ended. `turn`: the turn it ended, `null` when only helpers worked. `confirmed`: `true` nothing works any more ·
`false` it could not be confirmed, something may work on (its helpers stay `running`) · `null` this
harness has no way to tell. `background`: as in `turn_ended`, `null` when nothing beside the turn was ended.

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
| `thinking` | `e:<turn>:<k>` | `text`, `duration_ms` (not in a turn of trigger `harness`) |
| `tool` | `tool:<turn>:<call id>` | see below |
| `plan` | `e:<turn>:<k>` | `items: [{content, status, priority}]`, the whole list each time |
| `error`, `notice` | `e:<turn>:<k>` | `code`, `text` (English), `data` (values for the card; `retryText` = offer to send again) |

Between turns the key is `card:<id>` instead of `e:<turn>:<k>`. MC's own cards have keys that begin the
same way: a reader never lets a journal line change a row that MC wrote. No entry of a turn comes after
its end. Nothing the harness says is dropped: what fits nowhere is an entry between turns.

Next to a `text`: `chars` = its full length when the middle was cut out (over
128 Ki characters); `incomplete: true` = the process ended while it was being written, and
the harness does not know this text after a restart.

**`tool`**:

| Field | Meaning |
|---|---|
| `status` | `running` → `done` · `failed` · `stopped` · `unfinished` (its turn ended without an end of the step) |
| `kind` | what sort of step: `read` · `edit` · `delete` · `move` · `search` · `execute` · `think` · `fetch` · `other`. The words of ACP: a surface decides by this, never by `name` |
| `name`, `title`, `call`, `input` | the harness's own name, one line for a person, the call's id, what the tool was given |
| `result`, `result_chars` | text, `null` until there is some; the full length when cut (over 64 Ki) |
| `exit_code` | of a command, when the harness says it. omp says it only when it is **not** 0 |
| `found` | of a search: `{matches, files}`, each only when the harness counts it |
| `details` | what the harness says about the step beside its text, as it says it, at most 16 Ki; `details_cut: true` when shortened. Different per harness: for a detail view, not for decisions |
| `locations`, `ended_at` | paths it touched; when it ended |
| `diffs` | `{path, oldText, newText, truncated?}` |
| `images` | `{sha256, mime, bytes, file}` |
| `helpers` | sub-agents it started: `{id, agent, status, task, model, effort, tools, tokens, duration_ms, doing}` |

**The last line counts: `running` can come after `done`** (a sub-agent's step says
"done" right after its start) and then the step runs again, although the earlier line had a result.
No line of a step comes after its turn's end.

### Helpers

A helper (sub-agent) can work on when the turn that started it has ended. What becomes of it is a line of
its own:

```json
{"type":"helper","id":"LateHelper","step":"tool:t-9c…:call_1","status":"done","duration_ms":3066,
 "turn":"t-a1…","native_ref":"824be6a8"}
{"type":"alive","turn":null,"helpers":["LateHelper"]}
```

- `status`: `running` · `done` · `failed` · `stopped` (by Stop) · `interrupted` (its process ended). The words in
  a step's `helpers` are the same, `interrupted` aside.
- **The newest word about a helper counts**, in the `helpers` of a step or in a line of its own. **A helper whose
  newest word is `running` works, every other one does not.** So the open helpers are always known from the
  journal alone, also after a restart: the next start writes `interrupted` for each that is left, before
  its `opened`. Nothing has to be concluded from an `opened` or from a turn.
- `running` in a line of its own: a helper that had ended got a message and works again.
- `turn`: the turn in which the news came, `null` between turns. `step`: the step that started it, `null` when
  not known: such a line belongs to no entry, and the `cause` of the turn that the news started is what shows it.
- Several helpers can end with one cause: one turn, a line for each.
- **A helper of a helper** has no word here. The harness ends the outer one only when the inner one is done
  (measured on omp 18.14.2), so the outer one stands for both.
- While helpers work and no turn is open, `alive` comes at least every 30 s and names them. Open helpers
  without it for several times that long: nobody knows. So it is where `state` says `native_ids: "missing"`
  (a sealed place has no extension): there the end of a helper after the reply is not heard of, and nothing is claimed.
- **A quiet chat writes nothing.** That nothing is heard from it means nothing.

### `ref`: what the harness stored

One line for every message in the harness's session: its id there (stable across load, fork and
rewind) and what only the harness knows about it.

```json
{"type":"ref","turn":"t-9c…","keys":["e:t-9c…:2","tool:t-9c…:call_1"],"native_ref":"e5b2f024",
 "native_parent":"3fe230b7","role":"assistant","model":"mc-openai/x","duration_ms":812,"stop":"toolUse",
 "usage":{"input":1200,"output":40,"cache_read":0,"cache_write":0}}
```

- One message can be several entries (thinking, text, steps): `keys`. Set
  `native_ref` on them. `keys` is empty only for a message with nothing to show, for instance a try that
  failed (`stop: "error"`, `error`).
- **`native_ref: null` in an entry means "not known yet", never "none any more".** It never removes
  one you have.
- `role: "user"`: **the harness has the operator's message** — the confirmation of
  ADR-117 §5.2. **A slash command gets none**: the harness runs it itself and stores no message of the
  operator. For such a turn its `turn_ended` is the confirmation; do not wait for this line or offer
  the text again because it is missing.
- `role: "assistant"`, and `role: "custom"` for words the harness put in by itself (a `notice` here): the
  same rule, `native_ref` goes on the entries in `keys`.
- `role: "toolResult"`: the id of the stored result of the step in `keys`. The step keeps the id
  of the message that called it.
- `usage` is that one message's; `turn_ended.usage` is the turn's.
- When the ids do not come, the chat goes on and `state` says `native_ids: "missing"`. An entry
  without a `native_ref` offers no fork and no rewind.

### Compaction

```json
{"type":"compaction","key":"compaction:cbeff180","turn":"t-9c…","ts":"…","native_ref":"cbeff180",
 "first_kept":"380649e9","tokens_before":196040,"tokens_after":24268,"method":"snapcompact","text":"…"}
```

The harness replaced the older part of the conversation by a summary. The chat keeps everything; the
model knows only the summary and what follows from message `first_kept` on. `text`: the harness's short
line about it.

### Requests

```json
{"type":"request_opened","key":"req:el-3f…","turn":"t-9c…","request":"question","ts":"…",
 "data":{"message":"…","schema":{…},"plan_approval":false,"call":"call_2","counted":true}}
{"type":"request_opened","key":"req:perm:t-9c…:call_1","turn":"t-9c…","request":"permission","ts":"…",
 "data":{"title":"$ ls","tool_kind":"execute","call":"call_1","input":{…},"choices":[{"id","name","kind"}]}}
{"type":"request_closed","key":"req:el-3f…","turn":"t-9c…","status":"answered","answer":{"q0":"Red"},"reason":null,"ts":"…"}
```

A question with `plan_approval: true` has `plan_whole: true` when `message` holds the whole plan, else `plan_cut: true`. A reader takes one
with neither as cut and does not offer to approve it.

`status`: `answered` · `declined` · `cancelled` · `expired`. A chat needs the operator exactly while a
request is open. A permission that a rule answers without asking anybody is **no** request and has no line.
The last line of a key counts: **`request_opened` after `request_closed` under the same key opens it
again** (the harness asked again about the same call). `call` of a question: the step that asks it, missing when nobody
knows. omp asks before it names the call, so the question waits for it, half a second at most, and is then written
**once**. Nothing is added to it later: that would look like an exchange. With the call come the words of a question that
has no choices, which omp leaves out of its form when it asks several. A call
asks once; two questions that look alike without those words get none, because nobody can say which is whose. No request stays open after its turn's end.

### State

```json
{"type":"state","model":"mc-openai/x","effort":"high","mode":"default","title":"…","options":[…]}
```

**Only what changed**; a field that is not there is as before. After an `opened` everything known is said
again, in **several** lines: a part comes when the harness sends it (its commands, for instance, a moment
later). Until then the value from before is the best there is. `options` are the harness's settings with
their choices, `commands` its slash commands, `not_open` says that the harness's process does not start:
`{"since","code","next_try"}`, taken back with `null` or by the next `opened`,
`native_ids` is `ok` or `missing` (with `native_ids_reason`). The context reading is on
`turn_ended`.

### `gap`

```json
{"type":"gap","reason":"not_written","lost":12}
{"type":"gap","reason":"not_written","lost":null,"since":"…"}
```

The writer knows that something is missing here.

#### What a full disk leaves

While the disk takes no lines, they wait in the daemon's memory and get their `n` only when they are
written. So **a missing `n` never tells you about them**.

- The disk recovers in time: all lines are there, late (`at`), at their right places (`ts`). No gap.
- Too many wait: the oldest are dropped, the gap says how many (`lost`).
- The chat goes on in a new session meanwhile: the old journal's lines go on waiting, and its end is
  written when the disk takes it.
- The daemon ends while lines wait: the next start writes a gap with `lost: null` and `since`, from the
  empty `.missing` file, in every journal that has one, and closes what stands open there. `since` is when
  the first line had to wait, also after several starts on a full disk. What it says: between `since` and here messages, whole turns, or their ends can
  be missing. What it does not say: which.
- **What nobody can know:** a disk on which not even an empty file can be made, and a power cut that takes
  the last written lines. After a power cut the file is shorter than your offset (rule 3), or it is not
  and nothing shows it. No gap therefore means "the writer knows of none".

## Every code and reason

Closed lists: a surface translates them all. A new one needs a line here (a test compares this
section with the code) and is shown until then by its English `text`.

| Where | Values |
|---|---|
| `error.code` | `busy` · `chat_load_failed` · `chat_open_failed` · `chat_pin_failed` · `empty_turn` · `harness_error` · `mode_not_set` · `model_unreachable` · `new_session_failed` · `process_exit` · `provider_error` · `queue_full` · `queue_lost` · `rpc_error` · `session_held` (only in the old copy: the journal is the other process's) · `session_reset` · `stop_incomplete` · `switch_refused` · `turn_interrupted` |
| `notice.code` | `agent_ended_by_stop` · `background_result` · `chat_started_fresh` · `file_mention` · `harness_message` · `memory_cut` · `model_change_failed` · `model_change_timeout` · `model_busy` · `model_fallback` · `model_retry` · `new_conversation` · `sink_migration_skipped` · `still_closed` · `tool_result` |
| `turn_ended.reason` | `completed` · `cancelled` · `error` · `interrupted` |
| `turn_ended.code` | `empty_turn` (only tools, no text; reason `completed`) · `job_failed` · `mode_not_set` · `model_unreachable` · `no_end_seen` · `not_ended` · `process_exit` · `provider_error` · `restarted` · `rpc_error` · `session_replaced` · `stop_incomplete` |
| `turn_ended.by` | `harness` · `adapter` · `next_start` |
| `turn_ended.background` | `jobs` · `process` |
| `request_closed.reason` | `null` · `agent_gone` · `expired_by_switch` · `plan_changed` · `process_exit` · `restarted` · `session_replaced` · `stopped` · `timeout` · `turn_ended` |
| `opened.via` | `new_session` · `pointer` · `state` · `mc` · `restart` · `switch` · `model_change` · `load_failed` · `open_failed` |
| `closed.reason` | `new_session` · `switch` · `load_failed` · `open_failed` · `shutdown` |
| `gap.reason` | `not_written` · `error` (the writer failed at an event) · `changed_outside` (somebody else changed the file) |
| `state.native_ids_reason` | `not_loaded` · `no_report` |

`harness_message`: the harness said something outside every turn; one message is one entry. `background_result`: a helper finished
while the reply was still being written (a note for the model alone is none). `tool_result`: the result of a call nobody saw begin. All three
hold words meant for the model; a surface may fold them away.

`file_mention`: the files the harness read along with a message (`@name`), a line for each with its name and, in
brackets, the number of its lines; `data.files` is their number. **Never what is in them.** The name is the path inside the
chat's folder; of a file outside of it only the file's name stands there.

## What a reader has to do

1. Remember the byte offset behind the last line consumed, and its `n`. Offsets are **bytes**.
2. A line with an `n` it already has: skip it.
3. The record of the session is **incomplete**, and must say so, when `n` jumps, on a `gap`, on a
   complete line that is no JSON, when the file is shorter than the offset, or when the first line of the file
   is not `opened`. Go on reading after it.
   After a file that got shorter, or was replaced, start again at its first byte and forget the `n` you had:
   the writer goes on from the last line it finds, so numbers you know come a second time for new lines,
   and rule 2 would drop them. What you have already is recognised by its key.
4. Upsert `entry`, `compaction` and requests by `key`, set `turn` and `native_ref`; take the last content, keep the
   first `ts`. For `tool` do **not** keep an older result against a newer `running` line.
   (`chat_core/write.py` does that today for the old writers; the ingester needs it off.)
5. A key is unique in the chat, not only in the session.
6. **Take a line for what the place says, never for MC's word.** Only the kinds, roles, origins and fields
   listed here are stored (`docs/specs/chat-entries.md`, "What a place cannot say").
7. A line that was `replaced` is not a gap: keep what you had of the entry and show the note.
8. A picture is on disk before the line that names it. If it is not there when you read the line, the folder
   has let it go: say `missing`, do not wait for it.

## The open state

`<session>.open.json`: `format`, `session`, `n` (the journal's last line when it was written), `at`,
`chat`, and in `prompt` / `own` the open turns: `text` and `thought` (each `{key, ts, text}`, whole, growing),
`tools` (call id → `{key, ts, data}` with the output so far, only steps that run). Written at most every 250 ms while text grows.
A `key` here is the key the entry will have. Everything else in it belongs to the writer.
It is what a client that connects in the middle of an answer is shown at once.
