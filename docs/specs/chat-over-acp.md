# Chat over ACP — headless chat for ACP-driven agents

Status: accepted 2026-09-13 (operator: "all functions through the chat UI, no terminal tab for ACP agents"; boss agent: errors must land in the chat as a visible event).

## Problem

Agents with `OMP_DRIVER=acp` run their **tasks** through `omp acp` (one process per attempt, `bridge.run_acp_once`), but the Sessions **chat** still types into the native TUI in tmux window 0 (`agent_chat_input.send_text` → `tmux send-keys`). Two consequences:

1. The chat and the task path are two different brains — what the operator types never reaches the ACP session, and the Terminal view shows an idle second console.
2. Everything the composer offers (effort chip, `/model`, slash palette, Stop) is implemented as key presses against a TUI that, for an ACP agent, should not exist.

Hermes (host runtime) has no chat at all: the bridge drives a `hermes --yolo` TUI in tmux and the Sessions page shows nothing.

## Goal

For an agent whose driver is ACP, the Sessions chat is the **only** interface and it is complete: prompts, streaming preview, cancel, effort (thinking level), model switch, slash commands, and **errors** all travel over ACP. The Chat/Terminal toggle is not rendered for such agents (`headless_chat`). The same contract serves omp (container) and Hermes (host).

## Non-goals

- Multi-turn concurrency. One turn at a time per agent chat session. A second prompt while busy is rejected with `busy` — unless it asks for `mode: "queue"` (the chat does): then the daemon holds it and runs it when the running turn ends (FIFO, see the op table). The refusal writes a `busy` card for every caller except a wake-up: a prompt with `origin: "nudge"` is refused quietly — its caller (the omp bridge's poll) keeps it pending and retries on its next poll, so a caller that sends `"nudge"` MUST handle `busy` itself. `origin: "task"` still gets the card: no caller sends it to the chat daemon today, and one that did without a retry would lose the prompt without a trace (incident 22.10.2026: the omp bridge's wake-up, refused every 5 s while a reply ran, wrote up to 206 cards a day, and each card cut the running reply's thought and text in pieces). Under ACP the omp bridge also reads the daemon's `state` before a wake-up and sends nothing while `busy` is true; wake-ups are never sent with `mode: "queue"` (a held wake-up would come back into the composer on Stop/withdraw, and can be stale by then). Steering INTO a running turn is not possible over ACP: omp cancels the running turn when a second `session/prompt` arrives (omp 18.1.10 `AcpAgent.prompt`); steering needs omp's RPC mode (`steer`/`follow_up`).

Done, no longer a non-goal (fix omp-acp-no-tui-window, 13.09.2026): the native
TUI in window 0 was removed for `OMP_DRIVER=acp` agents — Mark saw the live
TUI as an idle "ghost" session in the Terminal view and does not want that.
Window 0 itself still exists (Boss: keep the Terminal reachable until the
live proof) but shows an `OMP_ACP_READY` banner + a plain shell instead of
launching omp; the health gate and the recycler were updated to match (see
`docker/omp-bridge/entrypoint.sh` / `omp-recycler.sh`, and
`agent_runtime_switch.OMP_READY_SIGNALS` on the backend side). `?view=terminal`
still works as a deep link.

## Architecture

```
Sessions chat (frontend)
   │  POST /agents/{id}/chat/input | keys | effort | GET history
   ▼
backend  agent_chat_input.py ── headless_chat? ──► ChatTransport
   │                                              ├─ DockerCtlTransport  (docker exec mc-agent-<slug> python3 /opt/omp-bridge/acp_chat_ctl.py <op>)
   │                                              └─ HttpCtlTransport    (POST http://host.docker.internal:18794/chat/<op>)   ← Hermes
   │
   ▼ reads (mount ~/.mc/agents/<slug>/omp-sessions/<encoded-cwd>/)
.mc/*.jsonl (transcript copy)  ·  .mc/previews/*.jsonl  ·  .mc/media/  ·  acp-chat-state.json
   ▲
   │ writes
acp_chat.py --serve   (long-lived chat daemon; one `omp acp` / `hermes acp` child, one ACP session, session/load on restart)
   ▲ Unix socket  $OMP_HOME/acp-chat.sock  (JSON lines request/response)
acp_chat_ctl.py <op>  (CLI shim used by docker exec)      ·      hermes-bridge.py /chat/<op> (HTTP shim on the host)
```

### Component: `docker/omp-bridge/acp_chat.py` (chat daemon)

- `ChatSession(client_factory, cwd, state_dir, sessions_dir)` — pure-Python core, testable with a fake ACP process (`tests/fake_acp_server.py`) or an in-memory fake client.
- Startup: move MC copies an older image left next to omp's files into `.mc/` (see "Storage" below); find the session to resume — the pointer `acp-chat.json` (`{"sessionId", "transcript"}`), else the state mirror (see "What survives what" below) — and follow it to a moved file (`sink_migration.remap`); `initialize`; try `session/load` with the stored id → on success append to the stored transcript file; when the load fails or the transcript is gone, `session/new`, a new transcript file and a visible `chat_error{code:"session_reset"}`, preceded by `chat_notice{code:"new_conversation"}` (see "A new conversation says so" below). No pointer at all, but an earlier chat copy in the tree → `chat_notice{code:"chat_started_fresh"}`. When the move did not run (lock held by a live run, unreadable list, error) the chat shows a `chat_notice` with `code: "sink_migration_skipped"` and the chat starts anyway. Before anything rewrites the state mirror, the start also reads what the previous daemon was doing: held jobs (`queue_lost`) and a reply it was running (`turn_interrupted`, see "Interrupted turns" below).
- Uses `acp_chat_events.ACPEventMapper` + `ChatEventSink` + `PreviewEventSink` exactly like `run_acp_once` (user line via `map_user_prompt`, streaming previews, one assistant text line per text segment, the turn's last line with stop reason and usage — see "Text segments" below).
- Thinking (20.10.2026): a thought's preview line carries `data: {"block": "thinking", "chars": <full size>, "startedAt": <iso>}` and only the END of the thought as `content` (≤ 2 000 chars — the file grows linearly). The backend passes these on the `preview` SSE event; the chat shows "Thinking · ≈N tokens · m:ss" instead of an answer preview. When the thought ends (next answer chunk, tool call, plan, the turn's final line or a chat error) ONE assistant line with a `{"type": "thinking", "thinking", "durationMs"}` block lands in the transcript. Usage/config updates do not end a thought.
- Running task in the agent chat (20.10.2026): the agent chat shows the chat daemon's session only (#898); a task runs in a session of its own (bridge header `taskId`). `GET /agents/{id}/chat/task-activity` reads that session through the same adapter (`find_task_session`, `tasks_in_own_session`) and the chat renders it as a separate "From the task" block — delivery, the newest steps, the running thought, more inbox tasks. Harnesses whose task runs inside the chat answer `applies: false` — Claude Code, omp under the native driver, and Hermes (over ACP the hermes-bridge hands a task to the chat daemon itself).
- `configOptions` (from `session/new`/`session/load` result and `config_option_update` notifications) and `available_commands_update` are kept in memory and mirrored to `sessions_dir/acp-chat-state.json` after every change.
- Permissions: `OMP_ACP_PERMISSIONS` policy (yolo → allow), same helper as the bridge. `ask`: see "What `ask` covers".
- **Steps had run already:** a card that offers "Send again" carries `ran: true` when the turn had called a tool. The card says that sending
  it again can repeat that. Only a tap sends.
- **omp asks the model again by itself** (429, 5xx, no connection), up to ten times, for minutes, and says nothing of it on ACP. The chat
  extension reports it (`auto_retry_start`), so this needs the chat journal. Once per turn, and not in its first
  10 seconds, the notice `model_busy` (429, 402) or `model_retry` stands in the chat, in the past tense, because it stays there. omp
  tries several times by itself before it tells an extension, so it came after 16 and after 32 seconds in measurements. Stop ends it.
- **The live preview** holds back a text that begins like omp's error line for its first 160 characters, and never shows where omp put a raw request.
- **The copy that takes no writes** (disk full, read-only): its lines wait in the daemon, in order, and are tried again with every
  new line and every 5 seconds. The daemon's log and `copy` in its state say so. Only when more than 8 MB wait are the oldest given
  up; then the card `copy_incomplete` stands in the chat as soon as it can be written again.
- Errors → transcript `custom_message` line, `customType: "chat_error"`, content = human text, plus `data: {"code": ..., "detail": ...}`. Codes: `rpc_error` (JSON-RPC error on prompt/config), `provider_error` (`401`/`403`/`429`/quota text detected in the error or in the final agent text when the turn produced no text), `empty_turn` (turn ended with stopReason `end_turn` and zero agent text), `process_exit` (child died; daemon restarts it and re-loads the session — `data.retryText` carries the operator's text of the turn that died, when its reply never came), `turn_interrupted` (the daemon restarted while a reply ran; `detail` is `turn <n>` or `turn unknown`, `data.retryText` the operator's text — see "Interrupted turns"), `model_unreachable` (the model's endpoint does not answer, or the engine stopped mid-request — omp's own error line says so, or the prompt failed with it; `detail` is omp's line, `data.retryText` the operator's text; decided before `provider_error`, `rpc_error` and `empty_turn` — see "The model is not answering"), `busy`, `session_reset` (the conversation to resume could not be opened; `detail` is `transcript_missing` when its transcript is gone, `model_missing` when omp cannot restore the session's model — the content then names the model, and `data.model` carries the name for the card in the UI language —, otherwise the exception), `mode_not_set` (plan mode was on and the agent did not confirm it again, so the message was not given to it — see "What the operator chose holds"; `data.retryText` the operator's text), `queue_full` (20 messages already held), `new_session_failed` (`session/new` refused; the current session continues), `queue_lost` (a restart dropped held jobs, and a `/new` that was running), `cancelled` is NOT an error (it produces an end-of-turn line with `stopReason: "aborted"`; every other turn that ends without `end_turn` — a failed prompt, a dead child — ends with `stopReason: "error"`, so the backend's turn-ended probe never reads a finished turn as working), and neither is a turn omp's own line calls aborted. Extra fields of a card go through `ACPEventMapper.map_chat_error(code, detail, text, data=None)`: they never replace `code` or `detail`, a `None` value is left out, and without `data` the line is exactly the one before S1-R5.
- Model pin (incident 19.10.2026): every `session/new` and `session/load` pins the selector read from the CURRENT `omp.env` (`acp_model.current_selector` — a runtime switch re-renders that file in the running container; the daemon's boot env goes stale). A selector the session does not offer is replaced by the offered model of the same provider and the chat gets a `custom_message` line `customType: "chat_notice"`, `data: {"code": "model_fallback", "previous", "current"}` (frontend `ChatNoticeCard`, `chat.notice.*`). The task path (`bridge.run_acp_once`) does the same, writes a refused pin into the task's chat as `chat_error`, and marks its prompts `attribution: "mc"` + `origin: {kind: "task"|"nudge"}` so the chat shows them as task events, not as operator bubbles.
- Socket server: `$OMP_HOME/acp-chat.sock` (path configurable via `--socket`), newline-delimited JSON; each connection = one request/one response.

### Text segments (22.10.2026, narrows Review #465 Option b)

Before: exactly ONE permanent assistant text line per turn, written at its
end. In a long turn the agent's words between tool calls lived only in the
preview slot, and all of them appeared as one block below every tool call
when the turn ended. The task path (`bridge.run_acp_once`) also glued every
thought into that line (measured: a finished bench task ended with a
514,640-character line holding its 54 thoughts a second time).

Contract now (both writers — the chat daemon and the task path — through
`ACPEventMapper`):

- **One permanent assistant text line per text segment.** A segment ends at a
  tool call, the start of a thought, a plan, a permission/elicitation card, a
  chat notice/error line, or the turn end (normal or failed). A
  whitespace-only segment writes nothing. An empty or non-text chunk (a
  thought chunk without words, an empty answer chunk) is no boundary: it
  ends neither the open segment nor the open thought.
- **Only the turn's last assistant line carries `stopReason` and `usage`.**
  Segment lines carry `stopReason: null` and no `usage`. When no text is left
  for the last line, it has `content: []` (the backend parser yields only the
  `usage` event for it — no bubble). The same holds for a turn whose only
  output was thinking: it still ends with its stop line.
- A turn without boundaries still writes exactly one line (unchanged).
  Previews never enter the transcript (unchanged); after a segment is written
  the next preview snapshot holds only the new segment, and a withheld
  snapshot of the written segment is never sent after it (writer throttle
  reset).
- The final line never repeats flushed text and **never contains thought
  text** — the task path builds it from `agent_message_chunk` text only.
  `outcome.final_text` (sentinel, reflection, auth/unreachable rules) keeps
  thoughts + reply exactly as before.
- After segments, the final line's text is the mapper's own unflushed rest.
  The chat's verdict ("The model is not answering") only cuts omp's error
  line off the END of that rest (`ChatTurnVerdict.cut_forms`; `()` hides the
  rest). Segments already written stay — they are on screen.
- A run that ends without a prompt result (error, child died) still writes
  the open thought and text before the error card (`flush_on_abort`).

Readers stay correct: the turn-ended probe (`omp_chat.transcript_suggests_turn_ended`)
sees a segment with `stopReason: null` mid-turn (working) and the final line
with `stopReason: "stop"` after it; a segment `message` clears the chat's
preview slot, and the chat reducer drops a preview snapshot that is not
newer than the newest assistant/thinking line (spec A PR-0).

### Storage: MC's copy lives in `<folder>/.mc/` (S1-R3, 20.10.2026)

A session folder (`<sessions root>/<encoded cwd>/`, e.g. `--workspace--`) holds
omp's own session files and MC's state mirror `acp-chat-state.json`. Everything
else MC writes for the chat lives one level deeper:

| What | Where |
|---|---|
| transcript copy (`ChatEventSink`, the file the chat view reads) | `<folder>/.mc/<ts>_<sessionId>.jsonl` — header unchanged (`type`, `version`, `id`, `timestamp`, `cwd`, `bridge: "acp"`, `taskId`) |
| preview channel (`PreviewEventSink`) | `<folder>/.mc/previews/` — always next to the transcript copy in use (`PreviewEventSink.beside`): an old copy the daemon resumed in place because the move did not run keeps its preview in `<folder>/previews/`, where the backend looks for it (`omp_chat.preview_channel`) |
| tool pictures (`write_media`) | `<folder>/.mc/media/` (next to the transcript copy) |
| state mirror | `<folder>/acp-chat-state.json` (unchanged) |
| pointer to the open conversation | `<folder>/acp-chat.json` in the container since S1-R4 (before: the unmounted `$OMP_HOME`); Hermes: its workspace |

**Why a folder, and why this one.** omp 18.10.1 treats every `*.jsonl` whose
first line (or second, after a title line) is `{"type": "session", "id":
<string>}` as one of its sessions. It lists them with `Bun.Glob("*.jsonl")`
per folder (`SessionManager.list`) and `Bun.Glob("*/*.jsonl")` over the root
(`listAll`), and load / resume / fork take the **younger** of two files with
one id. MC's copy carries exactly that header, so before S1-R3 omp listed
every chat session twice and often loaded MC's copy instead of its own file
(live 20.10.2026: "ACP session load was cancelled" for the current chat; the
daemon then started a new session without a word). `<folder>/.mc/x.jsonl`
lies two levels below the root, outside both globs — that alone keeps omp
18.10.1 away (checked with omp 18.10.1 on a copy of a session tree: with MC's
copies in `.mc/`, `session/list` with and without `cwd` showed only omp's
files). The leading dot is a second guard in case a later omp searches
recursively: Bun's docs say `Bun.Glob` skips dot names unless `dot: true`,
and a local Bun 1.3 does so — not checked at the Bun build inside omp's
binary, so it is an assumption, not a proof.
Changing the header would mean rewriting old files, and a new extension would
change every `*.jsonl` reader — moving the file changes neither.

**Contract.** `acp_chat_events.MC_SINK_DIRNAME` and the backend's
`omp_chat._MC_SINK_DIRNAME` are both `".mc"` (checked as text by
`backend/tests/test_mc_sink_dirname_contract.py` — backend and bridge share no
code). `acp_chat_events.find_sink(folder, sessionId)` returns MC's copy:
`.mc/` first, then the old place, never omp's own file (only a header with
`bridge: "acp"` counts; never blocks on a FIFO named like a session). The
backend reads both places, so it must be deployed before a bridge that
writes to `.mc/`. `.mc` must be a real folder: a symlink there is refused
(the sinks write nothing), never followed. The chat daemon looks up
tool names in omp's own file in the session folder and never takes a file
with MC's header for it.

**Moving old copies** — `docker/omp-bridge/sink_migration.py` (standard
library only, Python 3.9+, the same file in the image and in a checkout):

- In each folder directly under the sessions root (no dot folders, no
  symlinks) every `*.jsonl` directly in the folder with `bridge: "acp"` in its
  header moves to `<folder>/.mc/<same name>`; `<folder>/media/*` moves to
  `<folder>/.mc/media/` — only in a folder that holds an MC copy (moved now
  or before), so a wrong `--root` moves no unrelated pictures. One rename
  each, on the same file system, so the modification time stays (the
  backend ranks sessions by it).
- It never leaves the root. The session folders are the agent's own mount,
  so the agent can plant a symlink there, and the operator runs the move on
  the host with the host's rights. Every folder between the root and a
  source or target must be a real folder — checked when planning and again
  at each rename; a `.mc` or `.mc/media` that is a symlink or a file skips
  that folder with reason `unsafe_target`. Only regular files move. The list
  is written through a fresh `O_EXCL` temp file; a list or lock that is a
  symlink or a FIFO is never followed or waited on.
- Never: delete, overwrite (an existing target is skipped with a reason),
  touch a subfolder (`previews/`, omp's artifact folders — also those with
  MC's name pattern), a dot file (omp's `.<name>.jsonl.lock.os`),
  `acp-chat-state.json`, `acp-chat.json` or omp's files, or create a `.bak`
  name (omp renames `*.jsonl.<x>.bak` back into sessions).
- A copy omp also wrote into ("mixed file", three on the fleet from
  16.09.2026) moves like any other and is marked `mixed` with the count and
  types of omp's lines.
- The list `<root>/.mc-sink-migration.json` (never `.jsonl` — the backend's
  `*.jsonl` search would read it as a session) records a run that moved
  something; a command-line run also when it only skipped something (a
  refused move stays on record). A run with nothing to do is not recorded,
  nor a daemon run that only skipped (it would repeat at every start). Per
  file `{from, to, sessionId, task, mixed}`, paths relative to the root (host
  and container see different absolute paths). It is rewritten atomically,
  written before the first move and again after the last, so a crash in
  between stays traceable. A list that cannot be read stops `--apply` and a
  plain `--rollback`.
- The lock `<root>/.mc-sink-migration.lock` (`O_EXCL`) holds pid, time and
  host. Older than 10 minutes, or of a dead process on the same host → taken
  over; otherwise the run stops with `locked`. A lock time more than a
  minute in the future is garbage: the file's own time counts instead. A
  lock that cannot be created or removed (permissions) is `error`, not
  `locked`. The chat daemon plans read-only first and takes the lock only
  when something is to move.
- `rollback` moves each listed file back when its old place is free;
  `--all` also moves back copies written into `.mc/` after the move, and
  `.mc/media/*`. `--all` needs no list (it finds MC's copies by their
  header): with a damaged list it still runs, leaves that list untouched and
  records its run in a fresh `.mc-sink-migration.<time>.json` beside it.
  `remap(path)` sends an old pointer to the moved file (and a pointer into
  `.mc/` back after a rollback).
- Command line: `python3 sink_migration.py --root <sessions root>
  (--dry-run | --apply | --rollback [--all]) [--json]`; exit 0 ok, 1 error,
  3 locked.

**When it runs.** The real move runs on the host in a deploy window, with the
agent stopped and no task in progress: `--dry-run` (counts only), then
`--apply`, numbers checked, only then the new image and the recreate. The
chat daemon runs the same move at every start, before it reads its pointer —
only a safety net. Switched-off agents move on their next **recreate** with
the new image, not on `docker start` (that starts the old image's code); the
backend reads both places until then. Hermes moves its copies at the next
start of its chat daemon. Way back: stop the agent, `--rollback --all` on the
host, then the previous image.

### What survives what (S1-R4, 20.10.2026)

The daemon remembers the open conversation in the pointer `acp-chat.json`
(`{"sessionId", "transcript"}`). In the container it lives in the session
folder next to `acp-chat-state.json`, on the mount
`~/.mc/agents/<slug>/omp-sessions` (`build_session` sets
`state_dir = sessions_dir`). Before S1-R4 it lived in `$OMP_HOME`, which is
not mounted: every recreate (each new image) threw it away and the chat
started over without a word. Hermes keeps its pointer in its workspace.

**Which conversation a start resumes** (`ChatSession._read_persisted`) — the
first source that names a session id **and** a transcript wins:

1. the pointer `<folder>/acp-chat.json`;
2. the state mirror `<folder>/acp-chat-state.json` — the way over the deploy
   of S1-R4: the old image kept its pointer in `$OMP_HOME`, but already wrote
   this file on the mount.

One exception: a state mirror that is **strictly newer** than the pointer and
names **another** session wins over the pointer (logged as "following the
state mirror"). Every session switch (start, `/new`, reset) writes the pointer
**before** the state mirror names the new session — in the same locked step as
the switch, so no socket thread can write the mirror in between. A newer
mirror naming another session therefore means the pointer stopped being
written: a rollback to an image before S1-R4 (it writes only the mirror) and a
forward deploy after it, or a pointer write that failed (only a log line).
Reopening the pointer's session then would silently undo the conversation the
operator had open last. A newer mirror naming the same session is normal
operation and changes nothing.

`$OMP_HOME/acp-chat.json` is never read: a new image always means a recreate,
so it is empty there, and a stale one must never win over the mirror. The
transcript is then followed to `.mc/` (`sink_migration.remap`); a path the
file system refuses (too long, a folder the daemon may not enter) counts as a
missing transcript, never as a crash at boot. Fields of the pointer the daemon
does not know (P4 adds `homeSessionId`) stay when it is rewritten.

| What happens | The open conversation |
|---|---|
| restart in the same container (`docker restart`, or the chat daemon started again) | goes on: `session/load` from the pointer, same transcript file |
| recreate (new image, `compose up --force-recreate`) | goes on: the pointer is on the mount (the first start after the S1-R4 deploy takes the state mirror) |
| the omp child dies (`process_exit`) | goes on: the daemon respawns it and loads the session it had in memory; the replay stays out of the chat (`_muted_replay`) |
| rollback to the image before S1-R4, then forward again | goes on with the conversation that was open last: the newer state mirror wins over the pointer from before the rollback |
| any of the three after a **model switch** since the last turn | the conversation goes on, on the runtime's current model (17.12.2026: the old MC model id is an alias in `models.yml`, see below) — no card. Only a model of **another provider** still gives a new conversation and the card `session_reset` / `model_missing`, naming the old model (in the text and as `data.model`); a further chat pinned in MC gets `chat_load_failed` instead |
| the pointer's transcript is gone (also not in `.mc/`), or the file system refuses its path | a new conversation and the card `session_reset` / `transcript_missing` |
| no pointer and no state mirror, but an earlier chat copy (`bridge: "acp"`, no `taskId`) in the tree | a new conversation and the notice `chat_started_fresh` |
| a brand-new agent, or only task copies / omp's own files in the tree | a new conversation, no card |
| any restart or recreate **while a reply runs** | the conversation goes on, the running reply is lost: card `turn_interrupted` with the operator's text to send again (a crash of the omp child: `process_exit` with the text) — never resent on its own (see "Interrupted turns") |

In one sentence: **the conversation goes on across a runtime switch, on the
runtime's current model; a model of another provider gives a visible card.**
omp (since 18.6.3, checked on 18.14.2) refuses `session/load` under ACP with
"Could not restore model `<provider>/<id>`" when the session's last model is
not in `models.yml` — starting the child with `--model` does not change that
(#1174 assumed it did; the real binary said no on 17.12.2026). What omp does
take is an entry with the old id under the same provider. So former MC model
ids are **aliases** of the current endpoint (`docker/omp-bridge/model_alias.py`):

* `render-omp-config.sh` writes, on every render, every `mc-openai/<id>` the
  agent's omp sessions ran on (their `model_change` lines; MC's `.mc/` copies
  are not read) plus the list `model-aliases` beside `models.yml` — each a
  copy of the current model's entry with only id and name changed;
* the chat daemon heals the rest: a load refused on `mc-openai/<id>` adds
  `<id>` (models.yml and the list), a fresh child loads the session, and the
  daemon pins the runtime's model right after — the held message goes out;
* an alias is never offered (model chip, `_pin_model`, `_follow_runtime_model`)
  and cannot be picked (`config` answers `model_alias`): the engine does not
  serve that id. An explicit pick of the gone model falls back to the
  runtime's model with the `model_fallback` notice. A running child keeps
  the aliases of its start: a model that was an alias there is never
  re-pinned in place — the session moves to a fresh child;
* only omp's own top-level `model_change` lines count (not JSON shown inside
  a tool result); the daemon and the render write under one lock
  (`.models.lock`, flock), each from the file as it is then.

Proof on the real omp: `scripts/tests/omp_model_restore/restore_real_omp.py`.

The pictures of a conversation (omp's `blobs/` folder) survive a recreate
only with the mount from S1-R8 (`docker/omp-bridge/README.md`, "What lives
where").

### Interrupted turns (S1-R5, 20.10.2026)

A restart of the chat daemon (`docker restart`, a recreate, a bridge reload,
Hermes' `ChatDaemon.restart`) ends a reply that is running. omp gets no
second chance to finish it, and the new daemon never sends it again on its
own: a message the model already half-answered — maybe with tool calls that
changed files — must not run twice without the operator deciding it.

- Who wrote a prompt is part of the request: `origin` (control protocol
  below). `"operator"` is the operator's own message — the composer.
  `"task"` / `"nudge"` mean Mission Control wrote it (the names of the task
  path); the chat line is then an MC event (`attribution: "mc"`), not an
  operator bubble. Anything else, or no `origin` at all, is unknown and
  shown as before. **Only the operator's text is ever offered to send
  again** — fail-closed: hermes-bridge's dispatch and comment prompts and
  the omp bridge's wake-up go through the same session, and hermes-bridge
  delivers a task again on its own after a restart. One tap on its dispatch
  text (with an attempt id that may be stale by then) could run the task a
  second time. A caller that forgets to say who wrote a text costs a
  button, never a second run. State 22.10.2026: the composer
  (`POST /agents/{id}/chat/input` → `acp_chat_transport.prompt(...,
  origin="operator")`, and Hermes' `ChatDaemon.request` passing it on) says
  `"operator"`; the omp bridge's wake-up says `"nudge"`. Jarvis' voice relay
  and hermes-bridge's own dispatch (`ChatDaemon.prompt`) send none (unknown).
- While a job runs, the state mirror carries
  `current: {"kind": "prompt" | "new_session", "turn": n | null, "text": "…" | null, "truncated": bool, "startedAt": "…", "origin": "operator" | "task" | "nudge" | null}`,
  set when the job is claimed (`_claim_locked`), `null` when the job ends;
  the next job from the queue becomes `current` (a held job keeps its
  `origin`). `text` is the whole prompt — the same protection class as the
  held texts in `queue` — or `null` with `truncated: true` when it has more
  than 8000 characters.
- A daemon that stops mid-turn leaves `busy: true` and `current` on disk. A
  closed session writes nothing more — no state mirror, transcript, preview
  or pointer — from any thread: its ACP reader still hands over buffered
  updates while `close()` waits for the child, and one of them rewriting
  the mirror with `busy: false` would hide the cut-off reply. The next
  `start()` reads the mirror before anything rewrites it:

| previous mirror | the chat shows |
|---|---|
| `busy: true`, `current.kind == "prompt"`, `current.origin == "operator"` | ONE `chat_error` card `turn_interrupted` ("The chat restarted while a reply was running — nothing was resent automatically."), `detail: "turn <n>"`, `data.retryText` = the operator's text |
| `busy: true`, `current.kind == "prompt"`, any other `origin` | the `turn_interrupted` card ("The chat restarted while a reply was running.") — **no** `retryText`, no claim about resending |
| `busy: true`, `current.kind == "new_session"` | no card of its own: `/new` is listed first on the `queue_lost` card |
| `busy: true`, no `current` (an image before S1-R5) | the `turn_interrupted` card with `detail: "turn unknown"`, the sentence without the claim, and **no** `retryText` |
| `interrupted` set (a start before died before its card) | the same as for `current` |
| `busy` not `true` and no `interrupted` (idle, missing, unreadable) | nothing |

- The interrupted job is never used up before its card is written: from
  the moment `start()` reads it until the card is on disk, the mirror keeps
  it as `interrupted` (the same shape as `current`), although `busy` is
  already `false` again. A stop in between shows the card on the next
  start; a stop right after the card and before the mirror is rewritten
  shows it once more — twice, never not at all. The held queue (`queue_lost`)
  and open questions do not have this yet: a stop in that window loses
  their card, as before S1-R5.
- The omp child dying mid-turn is the other way a reply is cut off: the
  `process_exit` card carries `data.retryText` too — only for the
  operator's text, and only when the reply never came (a child that exits
  right after a complete reply leaves nothing to send again). The respawn
  only reloads the session.
- `retryText` is only ever the **whole** text, never a shortened one: an
  empty text or one longer than 8000 characters gets no `retryText` (the
  backend applies the same rule, `_RETRY_TEXT_MAX_CHARS`). The frontend's
  "Send again" button sends it through the normal send path, once, and only
  on the newest such card (S1-R7).
- No code path sends a prompt from `start()` or from the child restart.

### The model is not answering (S1-R6, 20.10.2026)

When the model's endpoint is gone (the engine stopped, the box is off),
omp 18.10.1 retries, gives up and sends its error line as ordinary text
(`agent_message_chunk`). The ACP stop reason is then `refusal` (omp's
pattern `refus(al|ed)` matches "ECONNREFUSED") or `end_turn` ("Unable to
connect …" without ECONNREFUSED) — never `error`. Before S1-R6 the chat
showed that line as the agent's answer. Now it is a card.

What the ACP text carries is not omp's final line word for word (live,
13 of 13 MC copies of such a turn, 20.10.2026): after retries omp's file
ends with `Retry budget exhausted after 10 retries: <line>`, while the
text carries only `<line>` — the message of the attempts it retried —
and in 3 of the 13 it is glued onto the model's last sentence without a
separator (`… the CLI.Unable to connect. …`).

- **The signal is omp's own session file** (the file named after the
  session, next to `.mc/`). omp writes every failed turn there as an
  assistant line with `stopReason: "error"` and `errorMessage`; an attempt
  it retried carries `retryRecovery.status` `superseded` or `recovered`, an
  abort is `stopReason: "aborted"`. After the turn the daemon reads what
  omp wrote since the job was claimed and takes the turn's final line: the
  last message line, when it is an assistant line that ends a turn (not a
  tool call, not a retried attempt, not followed by a user line). Whether
  omp's line is on disk when the prompt reply arrives is not proven, so the
  read tries 5 × 100 ms. It reads only for a turn whose text names a lost
  model or a stopped engine, or that has no text: an ordinary answer never
  waits.
- **omp's line is cut off the END of the reply**, in any form it takes:
  the final `errorMessage`, the same without the `Retry budget exhausted
  after N retries:` wrapper, or the message of an attempt omp retried in
  this turn. Whitespace does not count, the cut repeats while a form is
  still at the end, and the same words earlier in the text stay. What is
  left is the reply bubble; nothing left = no bubble.
- **One pattern** for the chat and the task path: `MODEL_UNREACHABLE_RE`
  and `UNREACHABLE_TAIL_CHARS = 300` live in `docker/omp-bridge/model_errors.py`
  (standard library, Python 3.9+); `bridge.py` (#897, tasks) imports them.
  The chat adds ONE narrower pattern, `MODEL_STOPPED_RE` ("stream timed
  out", "stream stalled", "socket connection was closed" — the engine took
  the request and stopped answering; live 19 final error lines, all with
  0 output tokens), read **only** from omp's own `error` line: in a model's
  text these words are far too common for the text rule, and the task path
  keeps its own handling of them (a transient error, the completion
  contract).

| the turn | the chat shows |
|---|---|
| omp's final line is `error`, its `errorMessage` matches `MODEL_UNREACHABLE_RE` or `MODEL_STOPPED_RE`, the reply text is only omp's line (in any of its forms) | **no** reply bubble, ONE `chat_error` card `model_unreachable` |
| the same after the model's own words (with or without a break before omp's line) | the bubble shows the model's words without omp's line, plus the card |
| the prompt fails with a matching error ("Internal error: Connection error.") | the card `model_unreachable` (before S1-R6: `rpc_error`) |
| omp's final line is `aborted` ("Interrupted by user", "Operation aborted") | no card at all, like Stop (no `empty_turn` either) |
| omp's final line is `error` with any other message (400, 401, 429, 500 …) | the card `provider_error`, by omp's field alone, whatever the words are. `detail`: its reason without secrets, paths, raw requests and types. `status`: the provider's HTTP status from omp's own field, and `refusal`: `access` (401, 403) · `limit` (402, 429) · `request` (400, 413, 422), nothing for any other. The line is cut off the reply, and the operator's own text can be sent again |
| omp's final line is `error` and is nothing but one of omp's own stop sentences ("Request was aborted") | as before S1-R6 (no text: `empty_turn`) |
| omp's final line is a real answer | as before: a model that talks about a refused connection or a timed-out stream stays an answer |
| no final line from omp (no file, unreadable, nothing written in time; Hermes has no omp file) | the text rule, `MODEL_UNREACHABLE_RE` only: the END of the text (300 characters) matches AND the stop reason is `refusal` OR the reply carries no `usage` at all (omp sends none for a turn without tokens). The bubble is hidden only without `usage` (tokens mean the model spoke) and only when the card's `detail` (240 characters) holds the whole text — a short reply the rule misreads (a Hermes slash command sends no `usage`) is moved into the card, never lost |

- The card: content "The model is not answering — check the Runtimes
  page. Your message is not lost.", `data: {"code": "model_unreachable",
  "detail": <omp's line, at most 240 characters>, "retryText": <the
  operator's whole text>}`. `retryText` follows the rules of
  `turn_interrupted`: only for `origin: "operator"`, only the whole text
  (at most 8000 characters). For any other origin the card has no
  `retryText` and says only "The model is not answering — check the
  Runtimes page." The frontend links the card to the Runtimes page (S1-R7).
  Since 22.10.2026 the composer's prompt carries `origin: "operator"`
  (backend and Hermes' HTTP twin), so these cards — and `turn_interrupted`
  (S1-R5) — offer "Send again" for the operator's own message.
- No chat state "waiting for the model": the turn is over and the card
  says it. `waiting_model` stays a phase of the task channel (#897).
- **Deliberate difference to the task path:** the task path has no omp line
  to ask; it reads the END of the turn's text, guarded by the completion
  sentinel. A model's own answer whose end talks about a refused
  connection is "unreachable" there and an answer in the chat; an engine
  that stopped mid-request (`MODEL_STOPPED_RE`) is the card in the chat and
  the task path's own handling there. For every #897 template with omp's
  error line, and for the live shapes (the attempt's line, glued onto the
  model's words), both say the same — the parity table in
  `docker/omp-bridge/tests/test_acp_chat_model_unreachable.py`.

### A new conversation says so, and who asked is on record (21.10.2026)

Incident: an operator's chat got a new, empty session (a `new_session` job).
Nothing in the chat said a new conversation had begun, nothing durable named
who sent the command, and the old session sat untouched on disk. Chat input
(`POST /agents/{id}/chat/input`, `/new` or `/clear`) is **not** the only way
in: the control socket answers anyone in the container — `docker exec …
acp_chat_ctl.py new_session` from a host shell, and the agent's own tools
(they run as the socket's owner) — and the hermes-bridge serves
`POST /chat/new_session`. The daemon also opens a new conversation on its own
when a restart cannot resume the old one.

- **Card in the new conversation** (`acp_chat.py`,
  `_note_new_conversation`): every conversation the daemon opens in place of
  another one starts with ONE `chat_notice` line, `data: {"code":
  "new_conversation", "previous": <old session id>, "current": <new session
  id>, "via", "reason"?, "kept", "requestId"?}` — its FIRST line, never in
  the old transcript. `via`: `new_session` (the control op: `/new`,
  `/clear`), `start` (a daemon start that could not resume: daemon restart or
  recreate), `child_restart` (the omp child died and the respawn could not
  resume). `reason` for a failed resume: `load_failed`, `model_missing`,
  `transcript_missing`. The red `session_reset` card follows and says only
  why ("Conversation not resumed"); the new-conversation card says that one
  began.
- **No reset is silent.** `kept` says whether the previous conversation's
  copy is on disk; only then does the card promise "the previous one is
  saved". Without it (`transcript_missing`, a `/new` after the copy was
  deleted) the card still comes, without that sentence. A start without a
  pointer keeps its own `chat_started_fresh` card. No reset, no card: a
  normal turn, a successful resume, a brand-new agent and a refused `/new`
  (`new_session_failed`) write none.
- **`requestId`**: MC's backend sends one with every `new_session`
  (`{"op":"new_session","mode":"queue","requestId":"<32 hex>"}`). The job
  carries it to the card and to the record below. Only a short token
  (`[A-Za-z0-9_-]{1,64}`) is kept; anything else counts as none.
- **State mirror `resets`** (newest last, at most `RESET_HISTORY_MAX` = 20,
  taken over from the previous mirror at start, only rows in the shape the
  daemon writes): every reset job and what became of it, and every reset the
  daemon did on its own — `{"id", "at", "via", "outcome", "previousSessionId"?,
  "sessionId"?, "reason"?, "requestId"?, "kept"?}`. `outcome`: `done` (a new
  conversation began), `failed` (omp refused `session/new`), `withdrawn`
  (`queue_clear` took a held `/new` back), `lost` (a restart dropped it,
  held or running). A queued `/new` names the session it really replaced: the
  one open when it RUNS, not when it was typed.
- **Frontend** (`ChatNoticeCard`): `new_conversation` and
  `chat_started_fresh` share the label "New conversation started" / "Neues
  Gespräch begonnen" (German UI label) and show the line's clock time in the app's one clock <!-- lang-de-ok -->
  format (`lib/clockTime`, with the day when it was not today);
  `new_conversation`'s sentence is "The previous conversation is saved." —
  none with `kept: false`. The card has an `action` slot for P4's "show
  previous" link; the session ids are data for it, never text.
- **Who asked — the activity event `chat.session_reset`** (agent page feed,
  `GET /activity`), one shape for all of them (`services/chat_reset_audit.py`):
  - Chat input: `POST /agents/{id}/chat/input` writes it at once. `detail`:
    the chat.* actor fields (`routers/agent_chat._actor`: `actor` =
    `operator` | `token` | `service`, `userId`, `actorName`, `actingAs`?,
    `auth`; a token acting as the first admin is named as the token, never
    passed off as the operator), `via: "chat_input"`, `command`,
    `handled_by` (`chat_daemon` — MC turned it into `new_session`;
    `harness` — the agent advertises its own `/new` or `/clear`;
    `terminal` — a TUI agent's CLI runs it), `outcome` (`accepted`,
    `queued`, `sent`), `request_id`, `queue_id`, `previous_session_id`,
    `new_session_id`. A refused reset writes no event; `/clear den Cache` is
    a message, not a reset.
  - The daemon's record: `ChatResetAudit` reads every headless agent's
    `resets` every `chat_reset_audit_interval` seconds (30). A row naming a
    request completes that request's event (`outcome` done / failed /
    withdrawn / lost, both session ids, `reset_id`) — the title never keeps
    saying "runs when the reply ends" for a reset that never ran. A `done`
    row nobody in MC asked for becomes its own event (severity `warning`):
    `actor: "system"` with `via: "daemon_start"` | `"child_restart"` and
    the `reason`; `actor: "outside_mc"` with `via: "control_socket"` for a
    `new_session` without request id; `actor: "unknown"` for a request id MC
    has no free event for (after a 120 s grace for the router's own write; a
    second session change under an already used id counts as unknown too —
    the id is readable in the mirror).
  - Every id from the container (the daemon's answer, the mirror) is kept
    only in a short, plain shape (`[A-Za-z0-9._:-]{1,128}`); a row with a
    field of another shape is ignored as a whole.
- Not here: Hermes' own `/reset` (advertised by `hermes acp`) passes through
  as a prompt — not recorded, not verified whether it changes the session.

### The chat never works its agent's own task (round-1 user test, 23.10.2026)

The omp container runs the chat in this daemon and every task in a separate
session the bridge opens. On 22.10.2026 the operator asked "how far are you?"
in the chat during a run. The chat session found the task with `mc me`,
looked for the run's files in its own workspace (`deliverables/<id>/`, not
`/deliverables/<id>/`), took the task for "not started" and did it again: a
second `index.html` with other colours, a progress comment after the review
handoff, a second `mc finish`. The day before, the same question right after
a run ended got "0 % — no task is running". Two layers:

- **Context (tell):** for an `acp-docker` agent the composer path
  (`POST /agents/{id}/chat/input`) asks `chat_run_context.run_context` for a
  block naming each task a run of this agent works on now or finished in the
  last 30 minutes (title, id, status, checklist, the run folder
  `/deliverables/<id>/`, registered deliverables, last note) plus the rule
  "answer from this, do not touch". It goes to the daemon as `context`; the
  daemon puts it in front of the operator's text for the model only — the
  transcript line stays the operator's text, the state mirror never shows it.
  Hermes (`acp-http`) gets none: its tasks run inside its chat session.
  Times are on the operator's clock (`settings.usage_timezone`, named once in
  the "State as of" line, `DD.MM.` added for another day) — never UTC: the
  chat repeated "01:04 UTC" while the UI said 03:03 (round-2 user test). The
  status is a plain word in the agent's `operator_language` ("in Arbeit",
  "awaits review"; a reviewer's own review card: "your review run is
  reviewing it"), never the raw code. The block tells the
  model to answer from it first and to read more only when needed; its read
  hint `mc task-get <id>` works in the chat: without `BOARD_ID` in the env
  the CLI takes the board from the agent's own `/agent/me`. Round 3 (t1
  NICE-4/5): when the operator wants to see `mc task-get`, the block asks for
  the fields that matter in plain words and times on the operator's clock,
  never its raw JSON (UTC timestamps next to local ones); and it calls the
  block and every read a snapshot — "as of HH:MM", never "since then" or
  "now", because the run keeps working while the chat answers.
- **Guard (enforce):** the daemon starts its `omp acp` child with
  `MC_SESSION_ROLE=chat` and its own `MC_CONTEXT_ENV_PATH`
  (`/tmp/mc-chat-context.env`, without the boot env's `TASK_ID` /
  `BOARD_ID` / `X_DISPATCH_ATTEMPT_ID`), so the chat never holds the run's
  attempt id. The `mc` CLI sends the role as `X-MC-Session-Role: chat`.
  `chat_session_guard.refuse_chat_task_write` answers 409
  `chat_session_task_write: …` to every run-state write from it on a task a
  run of this agent holds — assigned to it and live (`in_progress`,
  `waiting`, `blocked`, `user_test`, or delivered in the inbox; for a
  reviewer also the `review` card a review handoff gave it — dispatch intent
  `review_handoff` — for as long as it stays there, with no time limit:
  its review run works it) — or let go of within the last 30 minutes (the same window as the context block; it
  covers a human-review handoff that cleared the assignee — the incident's
  comment came 36 s after it): run-state comments (every type but
  `message`), status (`ack`/`finish`/`patch`), deliverables, checklist,
  `recover`, a blocking ask (`POST /agent/tasks/current/ask` with
  `blocking: true` would park the run's task in `waiting`), and the three
  calls that set the run's task to `blocked`: `mc question`
  (`/clarification`), `mc help` (`/help-request`) and `mc delegate`
  (`/delegate`, which also hangs a subtask and a progress note on it) — the
  answer or callback would start a second run — and the review verdicts
  `mc review` (`/review`) and `mc review-note` (`/review-note`): on the card
  its review run works the chat would decide the review that run is still
  doing (round-3 code review r1 S1). Reading, a plain question and
  a `message` comment (a reply in the task thread) stay open — the reply
  not on the card the agent's review run works, where any reviewer comment
  ends the review wait (`review_park`) and counts as the reviewer having
  spoken (`proof_gate`). The chat has no task env of its own, so it replies
  by id: `mc comment message "…" --task-id <id>` — the board-agnostic route
  takes a chat reply with `tasks:write` (everything else there stays
  `tasks:manage`), and both the chat's context block and its comment
  wake-up name exactly that reply (round-4 user test t1 SHOULD-1: told only
  what was refused, the chat claimed the server blocked a reply it never
  tried). The block also names, per `review` card, who decides it: the
  operator with the task view's two buttons, the agent's own review run, or a
  reviewer agent's run (t1 NICE-3). A chat reply never ACKs a delivered task and is
  stored as `chat_reply` (server-only type, shown like a `message`): no
  watchdog counts it as the run's sign of life (`task_evidence.last_real_activity_at`,
  the silent-mailbox clock, the stale check's `messaging.last_task_activity`
  and the stuck check's Guard 14 in `task_runner`) and it is no reviewer
  verdict (`proof_gate`) — "how far are you?" on a hanging run must not push
  the silent-card alarm, the nudge or the block back (round-3 r1 S3, re-review
  M1). The chat's thread messages (`mc msg`, `mc msg --thread`, a plain
  `mc ask`) carry `Message.from_chat` (set by the server from the role header,
  migration 0222), and the stale check's clock leaves them out for comm_v2
  agents as well. Not covered
  (round-2 review, "not too wide"): a task whose run ended more than 30
  minutes ago, and a task no run holds yet — e.g. the one the chat just
  created for itself (inbox, not delivered). Each refusal is a
  `task.chat_write_rejected` event in the task timeline (title only; the
  `action`/`status` dict stays in `meta.detail`), at most one per task and
  action every 10 minutes however often the model retries. The marker guards
  against an honest mistake of the model; it is not authentication.
- **Deliberately left open from the chat:** `mc msg`
  (`POST /agent/tasks/current/messages`, `/agent/threads/{id}/messages`) and
  a non-blocking `ask`. From the chat they never change the task status:
  both message routes skip the ACK handshake for the chat role, the same
  rule as the chat's `message` comment (round-3 code review r1 S2 — before,
  `mc msg` from the chat flipped a delivered task to `in_progress` behind
  the run's back). Also open: the PDF endpoints (`/agent/me/pdf`,
  `.../tasks/{id}/pdf`) and `visual-verify` (no run state); the MCP path
  (`mc-mcp.py`) sets no role, but omp does not use it.

- **Resume through a run:** an `acp-docker` agent holds no paused run session
  once its task turn ended on a blocking question. So an answer
  (`messaging.resume_task_after_answer`) re-dispatches like a parked card, and
  an operator `waiting → in_progress` unblock resets the dispatch handshake
  (`apply_unblock_notify_reset`) — the task continues in a new run, never in
  the chat. The bridge's comment wake-up into the chat says "read, tell the
  operator, change nothing" instead of "keep working"
  (`build_comment_nudge_text(chat=True)`).
  Known window: if the answer arrives while the run's own turn is still
  going (a continue-nudge in the same run session), the re-dispatch rotates
  the attempt id under it — from then on that run's status writes get 409
  (`stale_dispatch_attempt_id`) and the new run takes over. Accepted: the old
  run cannot finish the task a second time.

Rolling out needs both images: an old daemon ignores `context` and sets no
role (the guard then never fires); an old backend sends no `context`.

### Control protocol (socket and HTTP share the schema)

| op | request | response |
|----|---------|----------|
| `prompt` | `{"op":"prompt","text":"...","mode"?:"now"\|"queue","origin"?:"operator"\|"task"\|"nudge","context"?:"...","messageId"?:"…"}` — `messageId`: see "One id, one delivery". `origin`: who wrote the text (see "Interrupted turns"); only `"operator"` makes it offerable again. `context`: MC's run-context block, read by the model in front of `text`, never written to the chat (see "The chat never works its agent's own task") | `{"ok":true,"turn":n}` immediately (turn runs async) · busy + `mode:"queue"`: `{"ok":true,"queued":true,"queueId":"…","position":n,"at":"…"}` · busy otherwise: `{"ok":false,"error":"busy"}` (plus one `busy` card, except for `origin: "nudge"`: quiet, the caller must retry) · `{"ok":false,"error":"queue_full"}` |
| `new_session` | `{"op":"new_session","mode"?:"now"\|"queue","requestId"?:"…"}` — `requestId`: which request of MC's backend asked (see "A new conversation says so") | `{"ok":true,"previousSessionId":"…"}` — `session/new` runs in the worker; a new transcript file starts (the chat view follows it as a rollover), the old file stays, model + thinking carry over, the old ACP session gets `session/close`, the new transcript starts with a `new_conversation` card, `resets` gets a row. Busy: `{"ok":false,"error":"busy"}`, or held in the queue with `mode:"queue"` |
| `queue_clear` | `{"op":"queue_clear"}` | `{"ok":true,"dropped":[{"id","kind":"prompt"\|"new_session","text","origin"?,"at"}, …]}` oldest first |
| `withdraw` | `{"op":"withdraw","messageId":"…"}` — take ONE message back | `{"ok":true,"messageId":"…","text":"…"\|null,"delivery":{"state":"ended","reason":"withdrawn","attempt":n}}`, also when repeated; else see "One message by its id" |
| `delivery` | `{"op":"delivery","messageId":"…"}` — what became of it | `{"ok":true,"messageId":"…","delivery":{"state","attempt","reason"?}}`; else see there |

**One id, one delivery (ADR-117 §5.2).** A `prompt` may carry the sender's
`messageId` (`[A-Za-z0-9_-]{1,64}`). The daemon keeps a delivery state per id
in `acp-chat-deliveries.json` next to the chat's pointer
(`docker/omp-bridge/acp_chat_delivery.py`; the last 500 messages, no text,
open ones are never forgotten):

`queued → handed_over → ended(reason)`, or `lost(reason)`

An accepted message is answered with `messageId` and `delivery: {"state",
"attempt", "reason"?}`. The same id again:

| state of the id | the daemon |
|---|---|
| `queued`, `handed_over` | delivers nothing: `{"ok":true,"duplicate":true,"messageId","delivery"}` |
| `ended` with `withdrawn` (`withdraw`, `queue_clear`, `cancel` with `takeBack`) | refuses it: `message_withdrawn` |
| `ended` with `answered`, `cancelled` (Stop) or `empty_turn` (ran to its end without a text, for example tools only) | delivers nothing: `duplicate`, it is done |
| `lost` — it never reached the agent: a restart dropped the queue (`restarted`), or the turn failed before the hand-over | delivers it, `attempt` + 1 |
| `ended` with any other reason — the turn broke off: `interrupted` (daemon stopped mid-turn) or a card code (`process_exit`, `model_unreachable`, `rpc_error`, …) | delivers it, `attempt` + 1; a bubble this conversation already shows is not written again |

- `handed_over` is written **before** the text goes to the agent: omp confirms
  no message over ACP, so after a crash in between the message counts as "not
  confirmed" — never as "not sent". Nothing is ever delivered again on its own.
- What cannot be written is not sent: `not_recorded`. The same id with another
  text: `message_id_conflict`. A malformed id: `bad_message_id`. A refused
  message (`busy`, `queue_full`, …) is not known afterwards.
- The user line in the transcript carries `messageId`.
- After an interrupted turn the model may see the text twice: omp keeps the
  first one in its own history, and taking it out needs its rewind.
- Without an id nothing is recorded and nothing changes. `/new` is not covered.
- `POST /agents/{id}/chat/input` takes an optional `messageId` (UUID) and then
  answers 200 `{"messageId","duplicate","delivery"}` instead of 204;
  `delivery: null` = an agent image that does not know ids.

**One message by its id.** `withdraw` works while the message waits (also one held by Stop, and one
whose chat is still opening), when it was `lost`, and for an id nobody has seen: that one is remembered,
so a message that arrives late does not run. It is final, also after a restart: the same id is refused with
`message_withdrawn`, whatever its text. The start of a turn and `withdraw` share one lock, so a message is
taken back or it runs, never both and never neither.

It can be repeated and gives the same answer. `text` is the whole text or `null`, never a part: the daemon
keeps the texts of what was taken back in memory (2 million characters, oldest go first), and does not have
the text of a message a restart dropped. Both ops work on a chat that is not open, from what is on disk, and
open nothing.

`delivery.state` in these answers can also be `starting`: the turn has begun and the text is not out yet, or it is the first
message of a chat whose program is still starting: it waits for that and not for a turn. The ones behind it are `queued`.

| `error` | means | certain? |
|---|---|---|
| `already_running` (+ `delivery`) | `withdraw`: its turn begins or runs | nothing was done |
| `not_waiting` (+ `delivery`) | `withdraw`: its turn is over | nothing was done |
| `message_unknown` (+ `certain`) | `delivery`: no such id. `certain: false`: the daemon could not read its file, so it may have been here. `since`: of a message sent before that nobody knows, `null` = there is no such time. It is the later one of two: until when a daemon that kept no ids (an older image) ran here, and the last change of a message this one has forgotten (it keeps 500, and forgets all when its file is broken or gone). A clock that is set back moves no time here back. For a further chat that is not open the pool asks that chat and the agent's own, because the id may have been sent to either: when neither knows it, `certain` is true only if both are certain, and `since` is the later of the two | nothing was done |
| `message_withdrawn` (+ `delivery`) | `prompt`: this id was taken back | nothing was done |
| `not_recorded` | the withdrawal could not be written; the message still waits and will run | nothing was done |
| `bad_message_id` | not an id | nothing was done |
| `chat_opening` | the session is not open yet and the last process may still have this message | **nobody knows**, ask again |
| `not_started` | the daemon is closing | **nobody knows**, ask again |
| `unknown_op` | an agent image older than the op: this agent cannot do that yet | nothing was done |

**Stop and take back** (`cancel` with `takeBack: true`): one step. The stop counts first, so none of the
waiting messages can begin; then all of them are taken back, oldest first, with their whole texts:
`"withdrawn":[{"messageId":"…"\|null,"text":"…"}]` (a held `/new` is one of them). Of two callers one gets
them, the other an empty list. `"kept":["…"]` names messages whose withdrawal could not be written: they
still wait, held by the stop. Lost messages are not touched. **An answer without `withdrawn` comes from an
older image**: it has stopped and taken nothing back.
With a **list of ids** only these come back; every other message that waits is `lost` with the reason `cancelled`, `lost` names them, and
with **`others`**, a second list, only the ones in it: what is in neither came after the press, stays, and runs when the stop is over. An id of
either list that nobody here has seen yet was still on its way at the press: it is remembered for a minute, and when it arrives it is lost
(`others`) or refused as `message_withdrawn` (`takeBack`).
Lost ones: each can be sent again under its id. One without an id is named in the lists by its key in the journal (`local-…`), and `lost` calls it that. Without `others` it always comes back, because nobody could ask for it later; MC's own words (`origin` `task`, `nudge`, `handoff`) are dropped
and not named, because they belong into nobody's field.
**`cancel_turn`** is the same for one turn, by its id in the journal: when that one does not run any more it answers `turn_over`, when omp began it by itself and a prompt of ours runs beside it `turn_not_alone`, and without a
journal `unsupported`; each time it touches nothing. With a list in `takeBack` the lists count
in the first two cases: `{"ok":true,"stopped":false,"reason":…,"withdrawn":[…],"lost":[…]}`, and what runs is left alone. It is an op of its own so that an image that does not know it stops nothing.

A message for a chat that is still opening is answered with `messageId` and `delivery` (`queued`) like
every other. It is kept on disk (`acp-chat-early.*.json` in the chat's state folder) until the session
is open; a daemon that dies before says so at the next start (`queue_lost`, and `lost` for the id).

The queue lives in the daemon's memory only. A daemon restart (container recreate, bridge reload) drops held jobs; the restarted daemon reads the old `queue` from the state mirror and posts one `queue_lost` card listing them. The composer shows held messages from its own optimistic echo, so after a page reload or on another device they are not shown until they run (follow-up: render them from the state file's `queue`).
| `open` | `{"op":"open"}` | the next try to start the program comes now instead of after its pause, at the earliest 5 seconds after the last one began, and is not counted. `{"ok":true}`, also while a try is at work (then one more follows if it fails), or `{"ok":false,"error":"nothing_to_open"}` when none is waited for |
| `cancel_turn` | `{"op":"cancel_turn","turn":"t-…","takeBack"?,"others"?}` | as `cancel`, or `{"ok":false,"error":"turn_over"}` and nothing was touched |
| `cancel` | `{"op":"cancel","takeBack"?:true\|["<id>"],"others"?:["<id>"]}` | `{"ok":true}` at once. `takeBack`: see "Stop and take back". Stop also ends the background work, see "Stop ends the sub-agents too". Stop ends the run, not only the turn: messages held behind the cancelled turn do NOT start when it ends — they stay in the queue (state mirror `queue`, never dropped) and run, oldest first, ahead of the next prompt sent. The cancelled turn ends in the transcript with an assistant line `stopReason: "aborted"` (`content: []` when nothing else was written — no bubble) |
| `config` | `{"op":"config","id":"thinking","value":"high"}` | `{"ok":true,"configOptions":[...]}` / `{"ok":false,"error":"rpc_error","detail":"..."}` |
| `state` | `{"op":"state"}` | `{"ok":true, ...state}` |
| `answer` (P3) | `{"op":"answer","id":"el-…","action":"accept"\|"decline"\|"cancel","content"?:{…}}` | `{"ok":true,"status":"answered"\|"declined"\|"cancelled"}` · `{"ok":false,"error":"not_pending"}` (answered elsewhere, turn over, daemon restarted) · `{"ok":false,"error":"bad_content"\|"bad_action","detail":"…"}` (checked against the question's schema before omp sees it) |
| `stop_for_switch` (S3 item C) | `{"op":"stop_for_switch","chatId":"…"}` — a further chat only | `{"ok":true,"handedOver":[],"held":n,"stopped":bool,"idle":bool}` — the queue stays in the daemon and is HELD (it and every message that arrives now wait for the `switch`; without one the hold ends after `SWITCH_HOLD_SECONDS` = 30 s and the queue runs on the current session), open question cards end `expired` with `reason: "expired_by_switch"`, a running turn is cancelled and waited for at most `STOP_WAIT_SECONDS` = 3 s (well inside the backend's 10 s ctl timeout; `idle:false` if it did not end). `handedOver` stays empty; the backend still sends back what an older daemon handed over. A chat without a child: `{"ok":true,"handedOver":[],"stopped":false}`. The agent's own chat: `{"ok":false,"error":"switch_unsupported"}` |
| `switch` (S3 item C) | `{"op":"switch","chatId":"…","switchEventId":"<switch row uuid>","action":"resume"\|"start","nativeSessionId"?:"…","tryNativeLoad"?:bool,"package"?:"…","model"?:"<selector>","handoffText"?:"…"}` | `{"ok":true,"switching":true,"switchEventId":"…","handedOver":[]}` at once (sent over stdin: `--json -`, see the shim); the switch runs in the worker and its outcome goes to MC (below). `{"ok":false,"error":"busy"}` while a turn runs (F1, nothing changes) · `bad_switch` (+`detail`) · `runtime_env_unsupported` · `switch_unsupported` (the agent's own chat) |

**Stop ends the sub-agents too (ADR-117 §2.4).** `session/cancel` ends the
turn; a sub-agent it started works on without an event (measured, omp
18.14.2). So after the turn has ended, and before the chat says so, the daemon
runs `/jobs kill all` and then `/jobs` until it counts `Running: 0` — omp
commands without a model call, kept out of the chat. The count covers the whole
tree: sub-agents of sub-agents end with their parent (measured). `busy` stays
true until then.

| | end of the turn | `lastStop` |
|---|---|---|
| `/jobs` counts 0 | `aborted` | `stopped`, `via: "jobs"` |
| not confirmed within 5 s, an unknown answer, or `/jobs` not offered (never sent then: the model would get it as a question): the omp process is ended, the session loaded in a new one | `aborted` | `stopped`, `via: "process"` |
| the agent does not answer to Stop within 5 s (or to `/jobs`): its process and everything it started are ended, a new one loads the session | `aborted`, plus the notice `agent_ended_by_stop` | `stopped`, `via: "process"` |
| something of the agent outlived even that | `error`, plus the card `stop_incomplete` | `incomplete` with `detail` |

- Stop while idle does the same: a turn can end while its sub-agent works on,
  and omp then wakes the model by itself when that one is done (measured).
- omp counts a job as ended when it has told it to stop. A process that ignores
  the signal lived about 1.2 s longer until omp killed it (measured).
- **An agent that hangs.** Measured, omp 18.14.2 answers `session/cancel`
  within milliseconds in a command that ignores every signal, one that floods,
  an endless loop, helpers, a compaction, a long chat and with a silent model;
  with a seventh of a processor its slowest answer took 0.4 s. So 5 s
  without the end of the turn mean that it hangs, not that it is slow. Only the
  time in which the agent has the word counts, and it is counted, not read from
  the clock: a machine that slept held the agent too.
- **Everything it started** is its family of processes, and on Linux also what
  has left that family (every one inherits `MC_ACP_CHILD`): a server the agent
  had left running in the background goes too. They are held first, ended, and
  looked for again; only when all are gone the stop is confirmed. One that has
  left the family **and** emptied its environment (`env -i setsid …`) cannot be
  found, so the chat says "as far as they can be found".
- **Stop while a session is being opened** ends the new process that is tried.
  Nothing was sent; the next message opens the same session again. `/new` on
  the process that serves is left to finish; only when that process does not
  answer a simple question for 5 s either, it is ended like any other.
- `/new` typed after a Stop runs at once, before what the Stop holds.
- **A Stop concerns what was there when it was pressed.** A person's message that arrives after it lets the queue go on when the stop is
  over, oldest first, also while the stop is still at work or the new process still opens the session. MC's own words do not. A further
  Stop holds it again. One that was sent before the tap and arrives after it runs too, unless the Stop named it (`takeBack`, `others`).
- Only where the harness has such a command (`ChatSession(jobs_command=)`, set
  in `build_session`). Hermes has none: there Stop is `session/cancel` alone.

**Question cards and plan mode (chat package P3).** Only the omp container's
chat daemon advertises `clientCapabilities.elicitation.form` (`ChatSession(...,
elicitation=True)` in `build_session`); task runs (`bridge.run_acp_once`) and
the host-side chat bridge do not, so an unattended run never stops on a question.
omp then asks through `elicitation/create` (form mode): the daemon keeps the
JSON-RPC request open under its own id `el-<12 hex>`, writes a
`custom_message`/`acp-elicitation` line (`content` = question text, `data =
{elicitationId, message, schema}` with the schema cut down to the rendered
fields) and lists the id in the state file's `elicitations`. The `answer` op
replies to omp and writes a `custom`/`acp-elicitation-result` line (`data =
{elicitationId, status, content?}`). A question still open when its turn ends
(omp's own timeout — form mode has no `elicitation/complete` — or Stop), on
`/new` or a child restart is answered `cancel` and marked `expired`; ids a
previous daemon still listed are marked `expired` at start. URL-mode requests
and unusable schemas are declined at once. Plan mode needs no op of its own:
`config` with `{"id":"mode","value":"plan"|"default"}`; `current_mode_update`
updates the `mode` row of `configOptions` and writes a quiet `custom`/`acp-mode`
line (`data = {modeId}`); `session_info_update` is mirrored as `sessionInfo`. omp never sends a title: the daemon asks omp once for a short one (`acp_chat_title.py`, [omp-bridge README](../../docker/omp-bridge/README.md)), stores it as `sessionInfo.title` only while that is empty, and keeps the time of its try as `titleTried` (one try per chat and hour).
Backend: `POST /agents/{id}/chat/elicitation/{elicitation_id}` (admin, 409
`elicitation_not_pending`), `POST /agents/{id}/chat/mode` (admin; only values in
`capabilities.modeOptions`, which lists modes only when the agent reports at
least two).

**A plan to approve.** omp asks with the first twelve lines of the plan and `…`, but after a yes the agent works from the plan's file
(`<session file without .jsonl>/local/…plan.md`). So the daemon reads that file, up to 64 Ki characters, and the card has all of it: `message` is
omp's sentence, a line break and the plan. It takes a file that begins as omp shows it. Several can: a refined plan is often a file of its own. With the same text it does not
matter which; else it has to be the newest and be named after the title (`<title>-plan.md`), which is how omp chooses. One that begins alike and cannot be read whole can be the one that is meant, so then it is not certain
either; nor with a link, which is never followed. Then the line has `planWhole: true`, and only then can the plan be approved: MC treats a line
without it (an older agent image cut every card at 4,000 characters without a word) as cut and takes the choice away. Otherwise the line has
`planCut: true`, `message` is what omp showed, and approving is not among the choices, so an answer that approves is `bad_content`. What is whole is decided here, once: no layer
behind the daemon takes less, and one that had to cut would set `planCut` and take the choice away as well. `planTitle` is the title
by itself (300 characters), and the choices have a `code` when they are omp's known words. When somebody approves, the file is read again: a plan that is another
one by then ends the card as `expired` with the reason `plan_changed` (`reason` in both views), and the new plan is a new question for the same request of omp.
After the yes omp reads the file a moment later, and nobody sees what is changed in it from then on.
What counts as such a question is generous, because a later omp can put it differently and an ordinary question would offer to approve twelve lines:
it has omp's sentence or one of the known choices, in whatever shape; or its first line speaks of a plan and of starting it, and there is one now: the chat
is in plan mode, or the question can be showing a plan of this session. Else it stays an ordinary question that can be answered. The agent's own
questions (fields `q0`, …) are none. What is
offered is strict: every choice when the plan is certain, else only one that is known not to start it. That can be none, and the card can still be
declined or cancelled. A test goes red with every new pinned omp until somebody has looked at its words (`PLAN_WORDS_OF`).

A permission omp asks for (`session/request_permission`) becomes the same line with `permission: true`, one field `choice`, and what
the agent wants to do as `input`: whole, or, over 64 Ki characters, nested too deep or without any content, `inputCut: true`. `message` is only its title, at
most 200 characters. It ends with `…` when the daemon cut it; omp cuts a title at 80 characters itself and does not say so, so only `input` is what is allowed. Each choice has its `kind`, and `lasts: true` when it counts for more than this one time. Then
**`covers`** says for what: `{"tool": "bash", "until": "session"}` means that every use of this tool is allowed from now on, whatever the command, until
omp's session ends. `tool` is null when nobody knows it.

A plan's event has a `fingerprint` as well, the same as the entry of the chat core, when the server can compare it: the daemon has written the
question into the journal (`recorded: true`) and MC reads journals. Sent back with the yes, another plan is refused (409 `question_changed`).
When MC does not know the question (the chat core is behind, cannot read, or is not there), today's route passes the yes on, and the daemon decides: it
compares the file in any case. A permission is never allowed without the comparison.

A permission's event has the `fingerprint` of the request, the same as the entry of the chat core. `accept` sends it back as `question`; without it, or
with another one, the answer is 409 `question_changed`. `decline` and `cancel` need none. The same call asked again is another request
with an id of its own (`perm:<turn>:<call>:2`), so an answer that is still on its way for the first is `elicitation_not_pending`.

**What `ask` covers** (`OMP_ACP_PERMISSIONS=ask` together with omp's `approvalMode: write`). No agent is set to it yet:

- **`eval` and `task`**: omp asks about them with an ordinary question ("Allow tool: eval …", with "Approve", "Approve eval for this session" and
  "Deny"), and its text ends in the middle. The daemon makes a permission of it: `input` is the whole input of the step, which omp announces
  before it asks. It is certain which step is meant only when exactly one step of the tool runs that has not asked, no helper works, and, for
  `eval`, the code in the question is the beginning of the step's code. omp's text about `task` says nothing of the job, so there nothing
  more can be compared. Else there is no `input`, and only the "no" is left: two `eval` steps at once, or one while a helper works, can only
  be refused, and the agent has to ask again when it is alone.
  Nobody's answer is "Deny". A question that does not have exactly this form stays a question.
- **`ask` guards against mistakes, not against a program that wants to get around it.** What an agent can do at the worst is decided by the
  walls of its place. The chat daemon, omp and everything omp starts run as one user, and so all of it
  reaches the daemon's socket, which takes every answer. Two ways to change that were weighed on 23 December
  2026, and neither is built:
  - **The daemon under a user of its own.** The agent no longer reaches its socket, the journal and the state file. It is the larger change:
    the daemon must start omp as another user and still be able to end it, both need the session folder, and both images, the entrypoint and
    MC's way to the daemon change.
  - **MC signs each answer and the daemon checks it.** It takes a key pair, because the same user could read a shared secret. It closes the
    way of the answer only, and the daemon itself stays within reach.
  - **Both leave open** that omp itself decides whether a tool runs, and that what it starts runs as the same user as omp. So neither makes
    `ask` a wall. If more is wanted, the first way comes first: the second alone would look safer than it is.

  All agents run without questions today. Whoever wants to set the first one to `ask` puts this before the operator.
- omp does not ask at all for what it counts as writing in this mode: `write` makes its file without a question.
- `yolo` asks nobody. A kind it does not know is refused as before, without a card.

`state` / `acp-chat-state.json` schema:

```json
{
  "version": 1,
  "driver": "omp" | "hermes",
  "sessionId": "…",
  "busy": false,
  "turn": 12,
  "transcript": "/abs/path/…jsonl",
  "configOptions": [{"id":"thinking","category":"thought_level","currentValue":"medium","options":[{"value":"off","name":"Off"}, …]}, {"id":"model","category":"model","currentValue":"…","options":[…]}, {"id":"mode", …}],
  "commands": [{"name":"usage","description":"…","input":null}, …],
  "queue": [{"id":"…","kind":"prompt" | "new_session","text":"…","at":"…"}, …],
  "current": null | {"kind":"prompt" | "new_session","turn":12 | null,"text":"…" | null,"truncated":false,"startedAt":"…"},
  "resets": [{"id":"…","at":"…","via":"new_session" | "start" | "child_restart","outcome":"done" | "failed" | "withdrawn" | "lost","previousSessionId"?:"…","sessionId"?:"…","reason"?:"…","requestId"?:"…","kept"?:true}, …],
  "lastStop": null | {"turn":12,"outcome":"stopped" | "incomplete","via":"jobs" | "process","at":"…","detail"?:"…"},
  "updatedAt": "2026-09-13T12:00:00Z",
  "lastError": null | {"code":"…","detail":"…","at":"…"}
}
```

Slash commands are sent as prompt text (`/usage`, `/model X`); omp executes them inside `session/prompt`. Exception: `/new` and `/clear` — omp does not advertise them over ACP, so the backend sends them as `new_session` (queued behind a running turn) and the slash palette lists them; a harness that advertises its own `new`/`clear` keeps it. `/model` is additionally offered via `config id=model` so the composer's model picker uses the option list.

### Switching a further chat's pair (S3 item C, ADR-105, 19.11.2026)

Behind `CHAT_RECORD_ENABLED` (default off): the backend sends these ops only
for a further chat of an omp agent on the container daemon
(`acp_chat_chats.OmpChatDriver`, `chat_switch`'s driver for harness `omp`;
the agent's default chat keeps `AgentDefaultDriver`).

1. **Busy (F1).** `switch` is refused while a turn runs. MC's
   `stop_and_switch` first sends `stop_for_switch`: the queue is held in the
   daemon (new messages queue behind it, so nothing starts on the old pair
   before the `switch` arrives), open question cards end `expired` /
   `expired_by_switch` (F9, the package already names the open question),
   the turn is cancelled.
2. **The child ends**, a new `omp acp` child starts with the same cwd and
   environment. `model` (the pair MC asked for) is pinned instead of the
   agent's `omp.env` selector.
3. **Load first.** `action: "resume"` + `tryNativeLoad: true` (same harness,
   MC holds a pinned id): `session/load <nativeSessionId>`. Success = no
   package, reported `nativeResume: true`. Failure (e.g. `Could not restore
   model …`) = `session/new`. `action: "resume"` without `tryNativeLoad` is a
   switch back (F7): `session/load` of the old id or a failure — never a new
   session. `action: "start"` = `session/new` directly.
4. **Handoff turn.** A new session (or a switch back with messages in
   between) gets one first prompt: text `handoffText`, else env
   `OMP_ACP_HANDOFF_TEXT`, else `Continue.` (an empty value sends the package
   alone), `context` = the package, capped at `CONTEXT_MAX_CHARS_HANDOFF`
   (160 000, env `OMP_ACP_CONTEXT_MAX_CHARS_HANDOFF`; the run context keeps its
   8 000). The chat shows the text as an MC event (`origin: {kind:
   "handoff"}`), never the package. **Measurement M2 of the S3 plan is
   open:** whether omp takes a `context` above 8 000 characters and an empty
   first text is not measured yet — both are settings, not code.
5. **Report.** `PUT /api/v1/chat-record/agent/me/chats/{id}/switch/{event}/result`
   (agent token): `{"status":"done","nativeSessionId","nativeResume","realTokens"?}`
   after the handoff turn answered (or right after the load), or
   `{"status":"failed","error":{"code","detail"}}` with `process_start_failed`
   / `new_session_failed` / `model_unreachable` / `provider_error`. The pin
   route is never used for it (it refuses a re-pin while a switch is
   pending). A report MC did not answer is tried again before the chat's
   next message; MC's orphan sweep marks a switch nobody reported `failed`
   after 10 minutes. The chat's pointer names the new session only once MC
   took `done`; a `done` MC refuses (409: `switch_not_pending`,
   `switch_superseded`, `pinned_by_other_chat` — e.g. the backend's ctl call
   timed out and it wrote `failed`) puts the chat back on the session MC
   pins, with a `switch_refused` card — before the next message runs.
   **Model check (F12):** when `model` is set and the session refuses it, or
   omp would run a sibling instead, the switch is `failed`
   (`model_unreachable`) before any handoff turn. A handoff turn that answers
   with tools only (`empty_turn` in the chat rules) or is stopped still
   counts as `done`: the package is in the session.
6. **Failure (F2, F6).** The new child goes and the old session is loaded
   again — MC still pins it, so the daemon follows MC. If even that load
   fails, the chat shows `chat_load_failed` and sends nothing.
7. **Queue (F8).** The queue never leaves the daemon: it runs after the
   handoff turn, in order, on the new session (or on the old one after a
   failed switch). If no switch follows the stop (the request was refused
   after it), the hold ends after 30 s and it runs where the chat is.

Not built (open): another runtime than the agent's for one chat (the
daemon has one `models.yml` + `omp.env` per agent, so `runtimeEnv` is
refused and the backend driver fails such a switch with `other_runtime`),
and a chat whose agent has no omp chat daemon (Claude → omp: who owns the
chat after a harness switch is open, ADR-105 §8) — `no_chat_daemon`.

### CLI shim `acp_chat_ctl.py`

`python3 /opt/omp-bridge/acp_chat_ctl.py <op> [--json '{...}' | --json -]` (`-` reads the JSON from stdin: Linux caps one exec argument at 128 KiB, so the backend sends `switch` and any payload above 100 000 bytes that way, `docker exec -i`) → prints the daemon's JSON response, exit 0 when `ok`, 2 when `ok:false`, 3 when the socket is unreachable (`{"ok":false,"error":"unreachable"}`).

### entrypoint (omp image)

When `OMP_DRIVER=acp`, `start_native` additionally opens tmux window 3 `win3`: `exec python3 /opt/omp-bridge/acp_chat.py --serve`. Window 0 still exists but no longer runs the native TUI (fix omp-acp-no-tui-window, 13.09.2026) — it prints an `OMP_ACP_READY` banner and drops to a plain shell instead.

### Backend

- `Agent.headless_chat` (computed_field, `models/agent.py`): `True` when (`agent_runtime == "cli-bridge"` and `harness == "omp"` and `omp_driver_for("omp") == "acp"` — ADR-084, harness property; the ADR-081 slug list is gone) or (`agent_runtime == "host"` and `harness == "hermes"` and `settings.hermes_driver == "acp"`). Exposed in `AgentRead`.
- `agent_chat_input._target_kind` gains `"acp-docker"` / `"acp-http"`; `send_text`, `send_keys` (`Escape` → `cancel`, everything else → `InputNotSupportedError`), `set_effort` (→ `config thinking=<level>`; `EffortSwitchRejectedError` on `ok:false`), and a new `set_model(agent, name)` (→ `config model=<name>`) route through `acp_chat_transport.py`.
- `send_text` asks the daemon for `mode: "queue"` (a mid-turn message is held, not refused) and turns an exact `/new` or `/clear` into `new_session` unless the agent advertises that command itself; an agent image without the op answers `unknown_op` (its old `acp_chat_ctl.py` rejects the op in argparse: exit 2, empty stdout, `invalid choice` — the Docker transport reads that as `unknown_op`, not as unreachable) → 409 `input_not_supported` (never a prompt the model would play along with). Refusals the daemon does not show as a card itself (`not_started` → 409 `agent_starting`, anything else → 409 `acp_refused`) are errors, never a silent 204. `clear_queue(agent)` → `queue_clear`, exposed as `POST /agents/{id}/chat/queue/clear` → `{"dropped": [text, …]}`.
- `effort_capabilities` → levels from the thinking-level row of `configOptions` in `acp-chat-state.json` (id `thinking` — omp — or else the first row with category `thought_level` — Hermes: `reasoning_effort`); `set_effort` sends the matched row's own id back; `slash_command_capabilities` → `commands`; `model_options_capabilities` → `configOptions[id=model].options` (label = name, command = `/model <value>`). Missing/unreadable state file → empty lists with reason `acp_state_missing`; state file present but no thinking-level row → reason `harness_no_effort` plus `effortHarness` (never raises).
- `omp_chat.resolve_transcript_dir` accepts `host` + `harness == "hermes"` (dir `~/.mc/agents/hermes/omp-sessions`), so the Hermes daemon reuses the omp transcript format and the whole reader/preview stack unchanged.
- `_parse_custom_message`: `customType == "chat_error"` → `{"kind":"message","role":"teammate","source":{"kind":"error","title":"chat_error"},"error":{"code","detail"}}` so the frontend can style it.

### Frontend

- `Agent.headless_chat?: boolean` in `types.ts`.
- `ChatView`: when `agent.headless_chat` the Chat/Terminal toggle is not rendered and `effectiveView` is forced to `chat` unless `?view=terminal` is explicitly in the URL. Stop button sends `Escape` (unchanged API → cancel); for a headless agent it first calls `POST /agents/{id}/chat/queue/clear` and puts the held messages back into the composer, so the next held message does not start the moment the turn is cancelled. A mid-turn send shows as a queued row ("sent when the current reply ends") with take-back / edit, both backed by `queue/clear`.
- Error events (`source.kind === "error"`) render as a red-bordered system card with the code chip (Signal palette tokens, i18n keys `chat.error.<code>`).
- Effort chip, model picker and slash palette already come from capabilities; nothing hardcoded.

### Hermes (`scripts/hermes-bridge.py`, `HERMES_DRIVER=acp`)

- On start: import `acp_chat` from `$MC_REPO_PATH/docker/omp-bridge` and run `ChatSession` in a thread with `client_factory = ACPClient(command=["hermes","acp"], cwd=<hermes cwd>)`, `sessions_dir = ~/.mc/agents/hermes/omp-sessions/<encoded cwd>`, socket `~/.mc/agents/hermes/acp-chat.sock`.
- HTTP: `POST /chat/<op>` (JSON body) → socket → JSON response (status 200 on `ok`, 409 on `busy`, 502 unreachable).
- Task dispatch under `HERMES_DRIVER=acp`: `dispatch_poll_loop` sends the task prompt through the same `ChatSession.prompt` (so the chat shows the work) and waits for the turn to end; native TUI path remains the fallback when the driver is unset.


### A process that does not start ends no conversation

- A child that dies or does not answer while it loads the session says nothing about the session: it is loaded once more on a
  fresh child. When that fails too, or no child starts, the card `process_exit` ("restart failed") says so and offers the
  operator's text again, and the next message or setting opens the **same** session. Until 12/2026 the next message began a new
  conversation, and the agent had lost its context.
- Only an answer that refuses the session (`unknown session`, a model that is gone) begins a new one, with the card
  `session_reset`; a further chat never does (`chat_load_failed`).
- **One card for one outage.** The first message that cannot be given to the agent fails, with the card and its text. The ones after
  it wait in the queue, also when each is sent by itself. The next message, a further one or one sent again, tries the opening once
  more, and when it works they run in order, the oldest first. While something waits the daemon also tries it by itself, after 15 s, 30 s,
  1, 2, 3.5 and 4 minutes; then the notice `still_closed` says that it has stopped. The pauses vary by a
  tenth, so that the chats of an agent do not all start its program at once. A Stop ends that too. **Only a person who writes sets going
  what waits**, after a Stop as in an outage; MC's own words never do. After a Stop they run as a turn of their own and leave what is held where it is; in an outage they are
  refused with `busy`, else each would start the program past the pauses. A person is whoever gives the order: an approved request
  (`origin: "request"`) counts as one. What MC itself sends (a task,
  a wake-up) does not wait: its sender tries again.
- A further chat whose **first** opening fails for that reason waits and tries in the same way. It has no session yet, so no file of its
  own to say it in: when the tries are used up, its messages count as `lost` and the card `chat_open_failed` stands in the agent's
  own chat. A Stop holds them there too, and `queue_clear` takes them back.
  Whoever writes on begins the pauses anew; it is tried again at once, but not sooner than five seconds after the last try. A program that answers and refuses is no outage: that is said at once.
  A machine that cannot make a process at that moment is one. Why such a chat waits, and until when, stands in the
  state file of the agent's own chat: `chatsNotOpen: {<chat id>: {since, code, nextTry}}`.
- `/new` works without a living child: it is the way out of a session that kills every process that loads it.
- The same when the daemon itself starts (until 12/2026 it began a new conversation then): the chat is there with its history
  and the card, and the next message or setting opens the same session. `sessionId` in the state is `null` until then.

### What the operator chose holds

What plan mode is in omp 18.14.2 (tried): the agent is asked to plan; `write` and `edit` are refused outside the plan file;
helpers it starts then get reading tools only (`read`, `grep`, `glob`, `web_search`). **`bash` and `eval` still run**, and they
can change anything. So no text in MC may promise that nothing changes.

omp keeps a session's thinking level in its file and **forgets its mode**: a session that is opened again stands on
`default` (18.14.2, tried: the child died, the daemon started anew). A picked model is the daemon's own knowledge and was gone
with it. So the daemon keeps `choices` in the pointer's file: `{"mode", "thinking", "model": {"value", "over"}}`.

- **Plan mode is a promise.** Before every message, whoever sends it, the mode is set in this session of this child unless the
  agent has confirmed it there: by the option set it answers with, or by a `current_mode_update` within 2 s. That the call
  returned is no confirmation. Otherwise the message does not go in (`mode_not_set`), and the state shows the mode the agent has.
- It ends with the operator's own switch, which works even when the agent answers nothing, or when omp leaves plan mode after an
  approved plan. What a session says while it is being opened is no choice.
- `/new` and a chat switch take the mode along; a handoff turn that cannot have it does not run (the switch fails, F6).
- The switch is remembered before anything else happens, so it holds for a message that is sent right behind it, also while
  the child is still being opened. What the disk does not take does not count: `config` answers `mode_not_set`.
  When omp refuses plan mode while a message already waits behind the switch, that message stays out, and then the choice is
  taken back, because the operator was told that it is not on. Several devices are answered one after the other.
- `config` opens a child that died while the chat rested. A message that comes meanwhile waits for that child, and a Stop in
  that time keeps it out: it stands in the chat as stopped, and its delivery is `lost` with the reason `cancelled`, so it can be
  sent again. A view says "stopped", not "not received".
- Without `choices` (the first start after an update) the mode in the old state mirror counts.
- A picked model holds as long as the agent's own selector is `over`, the one it was picked over. After a runtime switch the
  chat follows again, for good: a pick that did not fit once is forgotten.

Other harnesses on this daemon: Hermes has no plan mode; its option of the category `mode` (`edit_approval_policy`) has another
id and is neither offered nor kept. Claude Code's further chats run without this daemon and have no plan mode in MC.

## Proofs (live, each PR before merge/deploy)

1. Message typed to the ACP agent appears as user line + streamed preview + final assistant line in the Sessions chat; `docker exec … acp_chat_ctl.py state` shows `turn` incremented.
2. `/usage` from the palette answers in the chat; `/model <other>` changes `configOptions.model.currentValue`.
3. Effort chip `high` → state `thinking=high`.
4. Stop during a long turn → turn ends with `cancelled`, no error card.
5. Sabotage: `config model=does-not-exist` → red `chat_error` card with `rpc_error`.
6. The ACP agent's Sessions page: no Chat/Terminal toggle; `?view=terminal` still opens the pane.
7. Hermes: chat message answered over `hermes acp`; history survives a bridge restart.

## Rollout

PR A (bridge daemon + ctl + entrypoint + tests) → PR B (backend) → PR C (frontend) → PR D (Hermes). Container recreate of the ACP agent only after Boss reports the #148 follow-up task finished; hermes-bridge reload only after Hermes' task G5 — both announced to Boss first.

## The journal beside it (ADR-117)

The chat core does not read this transcript but a journal the daemon writes next to it, off by
default: [chat-journal.md](chat-journal.md).
