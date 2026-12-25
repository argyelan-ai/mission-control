# ADR-117 — One chat core: entries with an order and `rev`, turns, requests, server-side state, one adapter contract

**Status:** Accepted (2026-12-22, operator go-ahead for the target picture of the chat and for its build) · Amendment 1 of 2026-12-22 worked in (see the section at the end) · amends ADR-103 §2–§3 (several writers → one) · amends ADR-068 and PRINCIPLES §8 rule 10 (print mode: one exception for chats, under a condition, §9) · amends PRINCIPLES §8 rule 7, ADR-106 §1 / §3 / §4 / §4a / §5 and ADR-109 §2.3 / E8 / E11 (§12, §13) · supersedes ADR-073 once the deletion list (§10) is done · amends the sink format of `docs/specs/chat-over-acp.md` · builds on ADR-102, ADR-107, ADR-113
**Date:** 2026-12-22
**Scope:** Architecture/Direction · Backend/DB · Backend/Services · Backend/API · Harness bridges · Frontend/Chat · Docs

> **How to read this ADR.** Every decision carries one of three marks:
> **[O]** decided by the operator (the accepted target picture of the chat,
> the statements of 2026-12-22, and the standing rules of AGENTS.md /
> PRINCIPLES.md) · **[T]** a technical choice of this ADR · **[G]** a gate:
> it waits for a measurement or an operator decision and is written as
> "holds if …, otherwise …". Nothing marked [G] may be built as if it were
> settled. "Measured" means measured on 2026-12-22 on the base commit, read
> only; a plan review of the same day checked the first draft against the
> code and the live record, and its corrections are part of this text.

## Context

Measured on the base commit (read-only):

- A message reaches an agent on **five** input paths, chosen by a branch in
  one function (`backend/app/services/agent_chat_input.py`, `_target_kind`
  and `send_text`): tmux keys into a container, a tmux window per further
  chat, keys through the host terminal bridge, the ACP chat daemon in a
  container, the same daemon over HTTP on the host.
- What the browser shows is read from the **harness's own session file**,
  polled every 0.1 s (`ChatTailerManager` in `transcript_chat.py`), and the
  state of a terminal harness is read off the **terminal screen**
  (`pane_state.py`). A harness that speaks ACP delivers structured events;
  the bridge writes them into a file **in the harness's native line format**
  (`docker/omp-bridge/acp_chat_events.py`) so the same file reader can parse
  them back (`omp_chat.py`). Structured data is translated twice.
- MC's chat record (ADR-103) is live, but it is a **copy**: four writers
  (the live sink inside the tailer, which runs only while somebody watches;
  the follower for further chats; the sweep every 600 s; the mirror for
  sealed places). An entry that changes later keeps its old `seq`
  (`chat_record.upsert_events`: "Sequence numbers are reserved for new keys
  only"), so "everything after N" misses updates.
- **`seq` is the order of arrival, not the order of the conversation.** In
  the chats of the long-running local-model agent, 7 695 of 56 746 entries
  (13.6 %) are older than an entry with a smaller `seq`, because sessions
  were imported late. Today's history reader therefore sorts by `(ts, seq)`
  (`chat_record.chat_history`). No entry has an empty `ts` (0 of 87 021),
  and an update never changes `ts` (`upsert_events`, the conflict clause).
- The stream to the browser has no cursor: events are published with a random
  id (`services/sse.py`), nothing reads `Last-Event-ID`, and after a
  connection loss the client reloads the last page.
- "Is a turn running?" is derived in at least seven places in the backend
  and re-derived in the client. Model and effort are read from four to five
  sources. A permission prompt exists as three unrelated mechanisms
  (terminal prompt answered by a keystroke, ACP elicitation rows, task
  approvals).
- The chat-related files are the most repaired ones in the repository
  (share of commits whose subject starts with `fix`, last six months:
  `transcript_chat.py` 30 of 50, the ACP bridge folder 91 of 141,
  `ChatView.tsx` 37 of 73).

The accepted target picture needs facts the code does not have today: "this
turn has ended" (the step chain folds), "this chat waits for you" (requests
as cards in the timeline, never silently denied), "nothing missed" after a
dead zone, and message actions (branch off, ask in a side chat, rewind,
edit, retry, pin) on every harness.

## Decision

### 1. What a chat is

1. **[O]** MC's database holds the truth of everything a chat shows. The
   harness keeps its native session only to resume (unchanged from ADR-103
   §1).
2. **[T]** A chat is a list of **entries** in `chat_events` (the table keeps
   its name). Every entry has:
   - `id` — its permanent identity (UUID, assigned by MC, never reused);
   - `source_key` — unique per chat, the idempotency key of its producer;
   - `ts` — the time it happened, set once when the entry is created, never
     changed afterwards, never empty;
   - `seq` — its arrival number in the chat, assigned once, never changed;
   - `rev` — the chat's change counter at the entry's last write. Every
     insert **and every update** takes the next `rev`. `rev` is never empty.
     Per chat it rises strictly; it is **not** gapless, because a change
     that leaves no row behind takes a number too (5);
   - `native_ref` — the harness's own id of that message, where it has one.
     Branch and rewind address the harness by **its** id (measured for two
     harnesses); the field exists from the first journal line on, because it
     cannot be added later for chats that exist by then.
3. **[T] The order of a chat is `(ts, seq)`.** `rev` is for catching up
   only, `seq` only breaks ties. Paging, anchors of branches and the point of
   a rewind use this pair (an anchor is stored as the entry's `id` and
   resolved to its pair). Reason: sessions can arrive late — measured above,
   and the one-time import of old sessions (§10) will do it again — so no
   arrival number can ever be the position. Alternative, rejected:
   renumbering `seq` once; the next late import breaks it again.
4. **[T]** `rev` and `seq` are reserved under the chat row's lock, in the
   same transaction as the write, by **one** function, which takes the lock
   **first**, then compares, then writes (taking it after the write lets two
   writers block each other). Commit order per chat therefore equals `rev`
   order, and a reader that asks for `rev > N` can never skip a row that
   commits later. The column and the function ship together: a release in
   which a writer does not know `rev` would leave rows without one.
5. **[T]** Entries are **items that may grow** (a tool call gets its result,
   a request gets its answer), not a pure append-only event log. Reason: the
   existing record is built this way (ADR-103 §2, "same key, fuller
   payload"), and catch-up by `rev` covers growth. Hiding an entry is a
   write too (it takes a `rev`). A change that leaves no row behind — entries
   deleted, moved to another chat, hidden or shown again by a clear — takes
   the next number of the same counter and stores it on the chat as
   `chats.reset_rev`; there is no second counter. The contract for a reader
   that holds rev N (the docstring of
   `backend/app/services/chat_core/write.py` is its source): if
   `N < reset_rev` or `N >= next_rev`, load the history again (entries went
   or came back without a row, or the counter is not the one N came from,
   for example after a restored backup); otherwise the entries with
   `rev > N` are everything that changed. The reader takes `next_rev` and
   `reset_rev` **before** the entries, or in one statement. Nothing
   disappears silently on a second device.
6. **[T]** Volatile data (text that is still growing, a running tool's
   output) is never stored as an entry and never written to the journal
   (§6). The adapter keeps the latest snapshot per chat in a small file of
   its own; the server passes it on so a reconnecting client sees the
   half-written answer at once.

### 2. Turns

1. **[T]** A **turn** is an entry (`kind = turn`, key `turn:<id>`): status
   `running | ended`, start, end, stop reason (`completed | cancelled |
   error | interrupted`), usage, the id of the message that started it and,
   where the harness offers one, its file checkpoint. Every entry produced
   inside a turn carries its `turn_id`.
2. **[O]** The step chain folds into one line when the turn has ended; the
   stop button exists while a turn runs. **[T]** Both read the turn entry
   and nothing else.
3. **[T]** A turn never stays open. If the adapter dies inside a turn, its
   next start closes the open turn as `interrupted` **in the journal of the
   session the turn belongs to**, also when that session can no longer be
   loaded and a new one starts.
4. **[T] "Stopped" means everything the turn started has ended.** Measured
   on the ACP harness: its cancel ends the turn at once, but a sub-agent
   started in that turn kept working and wrote its file afterwards, without
   a single event. So after a cancel the adapter ends the background work of
   the session (measured: the harness's own command for it works) and
   **checks** that nothing runs any more; only then the turn ends as
   `cancelled`. If the check fails, the adapter ends the session's process
   and resumes it; if that cannot be proven either, the state says "stop
   incomplete" and never "stopped". **[G]** Holds for sub-agents of
   sub-agents if the same command ends them too (not measured); otherwise
   ending the process is the rule, not the exception.
5. **[G]** Entries imported from before this ADR have no turn. Holds if a
   one-time derivation at import (a turn runs from an operator message to
   the next one) gives a correct fold on a sample of real chats; otherwise
   old history is shown unfolded and says so.

### 3. Requests

1. **[O]** Whatever waits for the operator appears as a card in the
   timeline, not as a popup; unanswered, the chat waits under "needs you"
   and nothing is denied silently.
2. **[T]** One entry kind `request` (key `req:<id>`) with a `type`
   (`permission | question | help | login`), a status
   (`open | answered | expired | cancelled`), the offered choices, a risk
   flag, and — once answered — who answered, when, and with which reach.
   A chat "needs you" exactly when it has an open request.
   **[O]** The reaches are: once · this chat · this website. There is no
   reach "always for this bot", because there is no bot a chat belongs to
   (§12), and none "always for this profile", because rights never come
   through a profile (ADR-109 §2.4, §13).
3. **[T]** The adapter **blocks** the harness until MC answers; answering is
   idempotent by request id. The decision (remembered permissions, reach,
   the red list) is made in MC only; a harness is only ever told "allow
   once" or "deny". MC keeps the remembered permissions itself and hands
   them to the adapter at every start (measured: Claude Code forgets a
   permission "for this chat" when its process is resumed). The rules
   themselves are a later ADR; this one fixes the shape.
4. **[T] Asking by effect needs two things, and reading the command is
   neither.** Measured on Claude Code: its permission modes judge the text
   of a command, not what it does — with an ask rule for one download tool,
   the same request sent through a script went out unasked. So: (a) the
   adapter registers MC as the host that is asked **before every tool use**
   (a declared capability, `tool_gate`), which also covers sub-agents; this
   is MC's one rule point; (b) the hard limit for "effects outside" is the
   network of the place — nothing leaves except through the guard of
   ADR-114 — not a list of command names. A harness mode that decides by
   itself what may go out is never used.
5. **[T]** A request of type `login` is never answered inside the agent's
   own browser tab. Measured: there the password could be read in every
   variant tried, also after the agent was disconnected. MC signs in through
   a separate, short-lived browser the agent has no address for, and hands
   over the session. The card says what that means: the agent never sees the
   password, but it can then do whatever that account can.
6. **[T]** The existing kinds `elicitation` / `elicitation_result` are read
   as requests of type `question`; no rewrite of stored rows.
7. **[G]** Holds if each harness waits for an answer for at least 30 minutes
   and across a backend restart without ending the turn; otherwise that
   harness reports `requests: degraded`, MC answers an unanswered request
   with "deny" before the harness's own limit, and the card says that the
   wait ran out — it never looks like an operator's no. Measured so far:
   Claude Code waited 12 minutes without a limit (longer not measured); if
   its process ends, the open request is gone and is asked again under a new
   id after the next message — the adapter then closes the old request as
   `expired` and never stops an idle process while a request is open.
   The ACP harness (measured): it waits without a limit of its own (330 s
   measured, longer not); after a cancel a late "yes" runs nothing; if its
   process ends with a request open, **no** new request comes after the
   resume — the adapter closes the card as `expired` and says "ask again".
   Today's daemon does not wait (600 s for one question, 3 600 s per turn);
   its limit must pause while a request is open.
8. **[T] The ACP harness asks through an extension of MC's own, not through
   its built-in question.** Measured: its sub-agents never ask, whatever the
   setting; "always" remembers the tool, not the command; and one tool can
   start a shell without the shell tool being asked. With a small approval
   extension loaded at start and the built-in question switched off, shell,
   write, script and the shell **inside a sub-agent** asked on one path, a
   no blocked there too, and no question came twice. The extension is a
   file of its own: the existing guard hook lets a command pass when it
   fails itself, an approval must refuse.

### 4. State

1. **[T]** One state document per chat, written only by the server
   (`chats.state`, with its own `rev`): turn status
   (`idle | running | waiting | stale`), the queue, open request ids, model
   and effort **as confirmed by the harness** next to the requested value,
   context fill, adapter liveness and version.
2. **[T]** The state is derived from the adapter's journal (§6) and from
   nothing else: no terminal screen, no file timestamp, no engine probe as a
   source of the turn status. The client holds no flag of its own for any of
   these facts.
3. **[O]** A control shows only what the harness reports (effort levels,
   model list). **[T]** Unknown means "not shown", never a guess; a value
   counts as confirmed only when the harness reports it back (measured: a
   nonsense effort level is answered with "success" and changes nothing).

### 5. Message identity, branches, retry

Message actions are a standard feature for every harness **[O]** (operator
message: time, branch off, rewind conversation and files, edit, copy, try
again after a failed send; agent answer: copy, branch off, pin, read aloud,
ask in a side chat, time). The model carries them:

1. **[T] Stable ids.** An operator message is created **by MC** when it is
   accepted, with a client-chosen `message_id` (UUID), key
   `msg:<message_id>`. The adapter echoes the same id when the harness has
   taken the message. No client matches its own message by text any more.
   Every agent answer is an entry whose `id` does not change when its text
   grows.
2. **[T] A retry never delivers twice and never swallows a message.** The
   adapter keeps, durably and per message id, a **delivery state**:
   `queued → handed_over → ended(reason)`, or `lost`. A repeated id that is
   `queued`, `handed_over` or ended is answered with its state and not
   delivered again. An id that is `lost` (the adapter's queue lives in
   memory and did not survive a restart) or whose turn was interrupted is
   delivered again as a new **attempt** under the same id — the same bubble
   in the chat, an attempt number in the entry. A plain list of "ids already
   seen" is not enough: it would refuse the retry of a message that never
   reached the harness. The adapter answers a repeated id itself and never
   passes it through (measured: Claude Code silently drops a message whose
   id it has seen).
   **[G]** Holds if the harness itself confirms the message (an echo or an
   acknowledgement the adapter can tie to the id); otherwise the adapter's
   own durable record is the only proof: it records `handed_over` **before**
   it hands over, and a crash in between leaves the message "not confirmed"
   — shown as such, offered for "try again", never resent automatically.
3. **[T] Branch off** creates a new chat with a **copy** of the origin's
   entries up to the anchor: new ids, each with `origin_entry_id`; the new
   chat names its parent (`forked_from_chat_id`), the anchor message
   (`forked_from_entry_id`) and a kind (`fork_kind = branch | side`). A
   branch is a fixed state: it must not change when the parent is rewound or
   cleared, must not lose its beginning when the parent is purged, and has
   one `rev` counter of its own. Pointing at the parent's rows instead fails
   on all three. A branch inherits harness, model and profile version (§13).
   Cost, measured on today's record: a chat has 49 entries in the middle and
   4 652 at the ninetieth percentile; the largest ones are the main chats of
   the fixed agents, which §12 retires.
4. **[O] "Ask in a side chat"** — the speech bubble under an agent answer.
   Decided by the operator on 2026-12-22: it opens a second chat, branched
   off at that answer, in the side panel; the main chat goes on untouched.
   **[T]** In the model this is the branch of 3 with `fork_kind = side`: a
   parent and an anchor message, own entries, own turns, own `rev`, the same
   read path and the same commands. No second mechanism, no "side question"
   entry kind, nothing written into the parent. Only marks differ: a side
   chat is listed at its anchor and in the panel, not in the chat list;
   "open as its own chat" sets `fork_kind = branch`.
   **[T] A side chat only reads.** It runs in the parent's place, because it
   asks about that work, so two sessions share one folder; the side chat's
   tools are limited to reading (the narrowing of §13.3) until the operator
   opens it as its own chat, which then gets its own place. Alternative,
   rejected: a side chat that may write — two sessions would change the same
   files without knowing of each other.
   **[G]** Holds if the harness can start a second session from a given
   message while the parent session lives; otherwise the adapter starts a
   fresh session and hands it the record up to the anchor (the handoff
   package), and the side chat says so in its first line. **[G]** "The main
   chat goes on" while its turn is still running holds only if such a fork
   is clean in the middle of a running answer; otherwise the side chat
   anchors at the last finished answer and says so. Measured for the ACP
   harness: a fork in a second process while the answer ran took 1.0 s and
   left the answer alone (inside the same process the harness refuses it);
   for Claude Code this is not measured.
   Measured for Claude Code: a fork from an idle, living parent works and
   leaves the parent byte-identical; its built-in side question has no
   tools, does not stream and remembers no earlier side question, so it is
   **not** what carries a side chat.
5. **[T] Rewind and edit** stay in the same chat: a `rewind` entry names the
   anchor; entries after it are marked superseded (kept, folded away, a new
   `rev`). Editing an operator message is a rewind to just before it plus a
   new message with a **new** id. Lines that arrive later from a session the
   rewind has replaced are stored as superseded at once.
6. **[G] Native support.** Holds if the harness can fork or rewind its own
   session at a given message (by `native_ref`); otherwise the adapter
   reports `fork: handoff` / `rewind: handoff`, and the new native session
   starts from a package built from MC's record (the mechanism of ADR-105).
   A harness that can do neither reports `no`, and the action is not
   offered. Measured for Claude Code: both work natively (branch = the id of
   the last answer that stays, rewind = the id of the operator's message);
   after a rewind by restart the old branch is no longer reachable through
   the harness, so "undo the rewind" rests on MC's record. The ACP harness
   (measured): over the wire it forks only the whole session — a target
   message sent along is ignored — and it offers no rewind there. With a
   small extension that uses only what the harness offers extensions, fork
   at a message, rewind and edit all work, addressed by the harness's entry
   id (§6.1). Its capability is therefore `native`, through that extension;
   chats recorded without the entry id do not offer these actions.
7. **[G] Rewinding files.** Holds if the harness or MC can restore the
   workspace to the state at that message and prove it (a checkpoint per
   turn, §2.1); otherwise "rewind conversation" is offered without "and
   files", and the card says the files stay as they are. Measured for Claude
   Code: it restores files it edited or created itself; files changed **by a
   command** stay and are missing from its preview, and a hand edit to a
   file the agent also changed is lost without a warning. The card shows the
   preview and names both limits before the operator confirms. The ACP
   harness cannot rewind files at all (measured: after a rewind the file
   still held the later content; no such function exists): it reports
   `rewind_files: no`.
8. **[T]** Pin is a flag on the entry (a write, so it takes a `rev`). Copy,
   time and read aloud need nothing beyond the stable id and the text.
9. **[T]** Branch, side chat, pin and rewind ship only after the old sink is
   gone (§10): while the way back of the first stage may still replace rows,
   nothing may hang on entry ids. Their columns are added with them, not
   before — an early column would fix a model before it is proven.

### 6. One writer

1. **[T]** Every harness adapter writes a **journal**: an append-only file of
   neutral events per native session, each line with a counter `n` that only
   grows. Line types: session opened, message accepted (with its id), turn
   started, entry (full payload under a stable key, with `native_ref` —
   never a delta, never a growing preview), request opened, request closed,
   state (model, effort, context, commands, capabilities), turn ended,
   error, alive. **For one tool the last state counts; final is its last
   end,** at the latest the end of the turn. Measured on the ACP harness: a
   sub-agent's step reported "completed" right after its start and then
   "in progress" under the same id for more than ten seconds; a later
   "in progress" opens the step again. (The first text of this ADR said "a
   result wins over a later running line"; the measurement refutes it.)
   **`native_ref` on the ACP harness is the harness's own entry id.** The
   message id on the wire is new after every load (measured: none in common
   between live, first and second load) and is never stored. The entry id
   is stable across load, fork and rewind, but does not travel over the
   wire: a small extension of MC's own, loaded at start, reports it after
   every message, and that report is also the confirmation of §5.2.
   Alternative, rejected: reading it from the harness's session file — the
   file reader §10 removes. After a restart the adapter resumes the session
   without a replay where the harness offers that (measured: it does, and
   the model still knows the conversation), so nothing old is written
   twice.
2. **[T]** **One ingester**, always running, follows every journal and is
   the only code that turns harness output into entries. It stores its
   position per journal (byte offset and last `n`), ignores a repeated `n`,
   and marks a gap in `n` as "record incomplete" for that session (the
   visible-failure rule of ADR-103 §4). It checks that the chat is not
   deleted before every write, like every writer today. It runs in the
   worker process; the stream (§7) runs in the API process and is woken by a
   content-free signal on the existing message bus.
3. **[T]** All other writes (operator messages, requests' answers, cards,
   switches, pins, rewinds, moves between chats) go through the same write
   function (§1.4). A ratchet test holds the list of modules that may write
   `chat_events`.
4. **[T] Who owns a session is a stored fact** (`chat_sessions.writer`),
   checked under the chat lock on every write, not once at start. Old
   clean-up code that removes rows by the prefix of their key removes by
   owner instead, so it can never delete what the core wrote.
5. **[T] One native session has exactly one process.** Measured on the ACP
   harness: the same session opened in two processes is neither locked nor
   warned about; both wrote on, and after the next load the second one's
   message was gone. The core rules it out in two places: the owner of a
   session is stored (`chat_sessions`, given out under the chat lock), and
   the adapter opens a session only with that grant and holds a lock file
   per session. At every restart and at the hand-over of 6, the old process
   is proven gone before the new one opens.
6. **[T] The hand-over from the old writers happens at the start of the
   adapter's daemon,** when no turn can run: the first journal line of a
   session says "opened; the old copy ends at byte X". The old writers read
   that session up to X and no further; the core owns it from there. A cut
   in the middle of operation would leave a window in which one message
   lands in both.
7. **[T]** Why a file and not a call from the adapter into MC: a sealed
   place has no network and MC fetches from it (ADR-114); and the backend
   restarts often — the journal is the buffer, the ingester continues where
   it stopped. One transport for every place.
8. **[G]** Holds if an entry is visible in the record within one second of
   being written, at the cost of one `stat` per active journal per tick;
   otherwise the adapter additionally sends a content-free wake-up signal
   and the ingester still reads the journal (the signal is never the data).
   **[G]** For sealed places the journal travels through the existing
   mirror, which copies every second for an active and every 30 s for an
   idle place. With a place per chat (§12) that is the normal case, not a
   side case: holds if eight places measured at once stay within the second
   at an acceptable load; otherwise each place gets one folder that holds
   only its journal and that MC can read directly.

### 7. One read path, with catch-up

1. **[T]** `GET …/chats/{id}/entries?after_rev=N` returns the entries with
   `rev > N` in `rev` order, the state document, and the chat's `next_rev`
   and `reset_rev` with the reader's contract of §1.5. Paging backwards through history is by
   `(ts, seq)`; the client sorts what it holds by the same pair.
2. **[T]** `GET …/chats/{id}/events` is the one live stream (SSE). The id of
   every frame is a `rev`; a client that reconnects with `Last-Event-ID`
   gets everything after it from the database, then the live frames. A push
   is a signal, the record is the truth (the rule of ADR-113 §4): the stream
   handler reads rows from the database, it does not forward payloads from
   a message bus.
3. **[T]** Volatile frames (§1.6) travel on the same stream under their own
   event name and carry no id.
4. **[O]** After a dead zone the chat says "connected again · nothing
   missed". **[T]** It may say so only when the catch-up read has completed
   up to the chat's current `rev`.
5. **[T]** No database connection is held for the lifetime of a stream (the
   standing rule after the pool-exhaustion incident).

### 8. Commands

**[T]** Every command addresses a chat, never an agent: send, stop, answer a
request, set model / effort / permission level, branch, rewind, pin. The
backend finds the chat's place and adapter. Routes keyed by agent are on the
deletion list (§10). From the first stage on, no new code of the core takes
an agent id as its key; where today's data only offers one
(`chats.legacy_agent_id`), the lookup sits in one function that §12 later
replaces.

**[T]** A command that changes history (rewind, edit) carries the last `rev`
its sender has seen. If the chat has moved on, the server refuses and says
so; the second device then shows "this chat has moved on" instead of
rewinding something its user never saw.

### 9. The adapter contract

**[O]** Harnesses other than Claude Code speak ACP; Claude Code is only ever
used unmodified. **[T]** Each harness has exactly one adapter that
implements this contract; a new harness is a registry entry plus an adapter
(ADR-107, PRINCIPLES §3 rule 11).

Operations: `open` (with MC's resume plan, the profile's tool list and the
remembered permissions) · `prompt` (message id, text, attachments, `queue`
or `steer`) · `cancel` · `answer` (request id) · `set` (option, value) ·
`fork` · `rewind` · `close` · `describe`.

`describe` returns the capabilities. A capability the harness lacks is
**declared**, and the surface follows the declaration — it never branches on
a harness name (PRINCIPLES §3 rule 4):

| Capability | Values | When it is missing or degraded |
|---|---|---|
| `text_stream` | yes / no | the answer appears when it is complete |
| `thinking_text` | yes / summary / empty / no | `summary`: text arrives in blocks, the step must not depend on flowing text; `empty`: the step is shown without text; `no`: no thinking step |
| `tool_output_live` | yes / polled / no | `polled`: output appears with a delay; `no`: when the tool ends |
| `tool_gate` | yes / no | `no`: MC cannot ask before a tool runs; the place must then be limited so that no question is needed (§3.4), and the chat settings say so |
| `tool_list` | yes / no | `no` together with `tool_gate: no`: a profile that limits tools is not offered for this harness (§13.3) |
| `queue` | native / adapter / no | `adapter`: the adapter holds follow-ups itself; `no`: sending is locked while a turn runs |
| `steer` | yes / no | no "steer now"; the message is queued |
| `cancel` | yes / turn-boundary / no | the stop button says what it will do; `yes` includes everything the turn started (§2.4) |
| `requests` | yes / degraded / no | see §3.7 |
| `models` | list / fixed | no model choice after the chat started |
| `effort_levels` | list / none | no slider |
| `context` | breakdown / total / none | fewer rows in the context view, or none |
| `fork`, `rewind` | native / handoff / no | see §5.6 |
| `rewind_files` | yes / limited / no | see §5.7 |
| `resume` | yes / no | after a restart the chat starts a new session and shows a reset card |
| `attachments` | kinds | others are refused before sending |
| `max_open` | number | the adapter closes the idle chat used least recently; all busy = a clear refusal, nothing dropped |
| `usage` | per turn / none | no usage line |
| `plan_window` | yes / no | no line for the subscription window |

**[T] A question to the harness that travels as a prompt is asked only
when the chat is idle.** Measured on the ACP harness: the context breakdown
is only available as such a prompt, and sent during an answer it cancels the
answer — as every second prompt does. The adapter asks right after a turn
ends, writes nothing into the history, and the state shows the last value
with its time. Commands that exist only in the harness's terminal are caught
by MC; sent over the wire they reach the model as a question.

**[T]** The contract is proven per adapter by one shared conformance suite
with recorded fixtures per harness version (the practice of
`docs/harness-dev-ring.md`). A harness version is pinned; a new version is
adopted only after the suite is green on it.

#### Claude Code in a chat [O] — decided under one condition

The operator's condition (2026-12-22): **only the normal subscription pays;
no extra credits.** Under that condition Claude Code runs for chats in its
structured non-interactive mode, started as the unmodified installed
program. This is one exception to the fleet-wide rule of ADR-068, for chats
through this adapter only; PRINCIPLES §8 rule 10 keeps holding for automatic
heads, and rule 5 is untouched — a local model under Claude Code is **not**
decided here and stays unavailable.

Basis, both of 2026-12-22: the vendor's published text says that, signed in
with a plan, this mode draws from the plan's limits, and that an announced
change to this is paused, not cancelled; and on the pinned version every
measured request reported the plan's window as its limit, no key as the
source of payment, and no extra usage.

**[T] Guards. All four are part of the adapter and are tested; a chat that
fails one does not run.**

1. **The start check.** A chat starts only if the program reports the
   subscription as the paying source and no API key as the source of
   payment. Otherwise it does not start and says why.
2. **A clean environment.** The adapter starts the program without any API
   key or provider variable (measured: a key in the environment wins over
   the subscription without a question), with the paid fast mode switched
   off, and offers no model or context size that bills extra usage in this
   mode.
3. **Stop instead of pay.** Before every message the adapter reads the
   usage state; if extra usage is switched on in the account, the message is
   not sent and a card says so. A frame that reports extra usage during a
   turn interrupts the turn at once. At the plan's limit a card names the
   time the window opens again. Honest limit: this bounds the cost, it does
   not make it impossible — one request can be billed before the interrupt.
   The only hard lock is the switch in the vendor account, which only the
   operator can set; MC shows its state and never claims more.
4. **Every update.** The version is pinned. A new version is adopted only
   after the conformance suite and a billing check (guards 1–3 on a test
   turn) are green on it and the vendor's text has been read again. If the
   vendor ends the rule the condition rests on, the adapter is switched off
   by its registry entry and the fallback below applies.

**[T] Sign-in.** Only through the program's own sign-in, inside the place;
MC does not read, store or pass on the subscription token, and does not
change the program. **[G]** Whether one sign-in serves all of the operator's
places or each new chat signs in again is the operator's choice between
comfort and isolation (see "Open with the operator"); until then the adapter
is offered only where a sign-in exists.

**What the measurement of the pinned version found, and what follows:**

| Fact (measured) | Consequence in the contract |
|---|---|
| Thinking text is empty unless a start switch asks for summaries; on larger models it arrives in blocks | `thinking_text: summary`; the switch is always set |
| Steps, results, errors and file diffs arrive as structured data; a file changed by a shell command carries no diff | the step chain needs no parsing of text; such a change shows no diff |
| A running tool's output is available on request only, from about 3 s on | `tool_output_live: polled` |
| A permission request arrives as data and waits (12 min measured); a host hook sees every tool use first | `requests: yes`, `tool_gate: yes` — with the limits of §3.4 and §3.7 |
| Stop ends a turn within milliseconds; a killed process leaves a started command running | `cancel: yes`; the adapter interrupts before it ends a process and ends the whole process group |
| After a killed process the conversation resumes, but the half-written answer is unknown to the model | the journal keeps that text and shows it as interrupted |
| Model and effort change during a turn; after a resume both fall back to the defaults | both are handed over at every start; the state shows the value read back |
| Context breakdown and the plan's window are reported | `context: breakdown`, `plan_window: yes`; no percentage before the first answer (the limit is not final until then) |
| Start and resume take under half a second; eight idle processes in a container need about 1 GB | idle chats are stopped and resumed on the next message — never while a request is open |
| Two switches this path needs are missing from the program's help and exist only in its SDK | named as a risk; guard 4 catches a change |

**Fallback [T], if a guard can no longer be met:** the operator chooses
between (1) *no Claude Code chats in the product for now* — the model window
does not offer the program, the shared code stays free of terminal reading,
re-checked on every pinned version — and (2) *an adapter over the program's
interactive terminal mode,* with declared limits (`requests: degraded`,
`thinking_text: empty`, `cancel: turn-boundary`); the terminal-reading
modules then move behind that adapter and §10 lists them as kept. In every
case the core, the read path and the client are the same.

### 10. Deletion list, counters and dates

**[O]** One coherent code base; no second path stays beside the new one.
**[T]** PRINCIPLES §8 rule 7 applies: nothing is deleted without two weeks
of measured non-use and a way back. So every item gets a **counter from the
day the core ships** (calls per day, written to the existing metrics), a
**condition**, and a **date rule**. `T(n)` is the day stage *n* is switched
on for all chats of the harnesses it covers. A ratchet test holds the number
of call sites of each item: it may only fall. An item still alive 30 days
after its date rule is reported to the operator as an overdue crutch
(PRINCIPLES §3 rule 6).

| Item | Counter | Deleted when |
|---|---|---|
| Live sink in the tailer, follower for further chats, 600 s sweep, live stream of further chats, turn state from the file | rows written per writer | T(1) + 14 days with 0 rows from them for journal-backed sessions; fully once no harness is left without a journal |
| Bridge sink in the harness's native line format, and its move script | sessions with a native-format copy read | T(2) + 14 days (the old view is the last reader) |
| Parser of that native format | files parsed | after the one-time import of old sessions, and when no agent runs that harness in its terminal mode (14 days, counter 0) |
| Client hooks that load a chat (three), the old chat view and composer, the pinned prompt card answered by a keystroke | page loads of the old view | T(2) + 14 days with 0 loads |
| Routes keyed by agent under `…/agents/{id}/chat/*` | requests per route | when their chat-keyed counterpart is live and the counter is 0 for 14 days |
| Input branches by delivery path in `agent_chat_input.py` | calls per branch | per branch, when its harness sends through an adapter, 14 days at 0 |
| Tailer, terminal-screen probe, terminal preview, pipe stream, fresh-session marker, one terminal window per further chat | calls | **[O]** after the fixed agents are retired (§12; the lead agent's terminal chat is retired, not moved) and unless the fallback (2) of §9 is chosen: T(11) + 14 days. With that fallback: kept, moved behind the terminal adapter, removed from this list by an amendment |
| The old one-shot CLI runner for the retired runtime kind | calls (0 agents have that runtime today) | its own small change, after 14 days at 0 |
| Settings that select an old path: the native driver default of the ACP harness, the host harness's driver switch, the record flag, this ADR's own mode switch | — | each with the last item it guards; the mode switch of this ADR at T(1) + 30 days |

Not on this list, named so it is not forgotten: the task delivery loop of
terminal harnesses. If a harness's chat moves to an adapter while its tasks
are still typed into a terminal, that agent has two brains — the cause of
the duplicated-task incident behind `chat_session_guard.py`. A stage that
moves a harness's chat must say what happens to its task delivery.

### 11. What stays

`chats`, `chat_sessions`, `chat_events` and their API (ADR-103); the chat
daemon of the ACP bridge with its queue, pool and resume (split into a
harness-neutral part and the ACP wire) — the pool keeps its purpose under
§12 as "one main chat plus its side chats" per place; the registries
`chat.event` and `chat.card` (ADR-107, ADR-113 — a card stays a reference
written by `write_card()`; a request is not a card); the voice call
(ADR-115). The comms tables (ADR-100) and the voice's agent mode stay until
the stage of §12 decides about them.

### 12. No fixed agents [O] — its own late stage; before any deletion: the list, a backup and a separate yes

Decided by the operator on 2026-12-22: there are no fixed agents any more —
neither the lead agent, nor the local-model agent, nor the other
long-running ones. There are only chats; a chat is at the same time the
bot; the user starts as many as wanted; **every chat gets its own isolated
place**. A chat belongs to no bot. It is created from a profile, a model
and a harness (§13); the profile is a choice, not a running agent.

1. **[T]** The chat model above needs no agent: an entry, a turn, a request
   and the state hang on the chat. A chat names its place and its profile
   version. Rights come from the place (ADR-109 §2.4), and the adapter runs
   inside it.
2. **[T] What "isolated" covers.** A place per chat has its own working
   folder; its own token and rights; its own harness processes (the main
   chat and its side chats, nobody else's); its own network rule (for a
   sealed place: none but the guard of ADR-114); and its own browser — one
   browser process with its own profile folder per chat, started when
   needed and closed cleanly, not one area inside a shared browser.
   Measured: areas inside one browser share the clipboard, let a raw remote
   connection read every area's cookies, and lose their sign-ins at a
   restart; a browser of its own costs about 100–110 MiB more and starts in
   0.1–0.3 s. The browser part replaces the shared browser of ADR-088 and
   gets its own ADR in its stage.
3. **[G]** Holds if a place per chat starts fast enough and enough of them
   fit in memory for the agreed number of chats working at once (to be
   measured per harness; today's one container for all chats of the
   local-model agent uses 965 MB; one process of the ACP harness needs
   about 145 MB with a short chat, eight about 1.2 GB — long chats and the
   place around the process are not measured); otherwise idle places are stopped and
   resumed on the next message (`resume`), and the limit of places working
   at once is shown — never a silently shared place.
4. **[O]** The lead agent's terminal chat is retired, not moved to an
   adapter.
5. **[T]** Retiring is **not** part of the chat stages. It is one late
   stage of its own, because today's agents carry more than a chat
   (measured: 31 foreign keys to the agent table in 20 model files). That
   stage delivers, before any deletion, a list for the operator: what hangs
   on an agent today — tasks and everything that hangs on them (§14), task
   delivery and its watchdogs, one-job runs,
   inbound channels, the voice's agent mode, workspaces and containers,
   memory and instruction cards, tokens and scopes, the comms directory and
   groups, the runtime binding, usage history — and for each: replaced by
   what, or dropped, with the measured use.
6. **[O]** Before any deletion: the list, a backup, and a separate yes of
   the operator. **[T]** The order follows PRINCIPLES §8 rule 7 and
   "reversible first": the list → backup → build what replaces → pause →
   two weeks of measured non-use → the operator's yes → delete. Until then
   the agents keep running as built. History rows (usage, cost, record)
   outlive the agent they point at.

What this overrules in earlier decisions; the stage of 5 writes the ADR that
replaces these parts in detail:

- **ADR-106** §1 ("an agent stays, as who a chat starts with: a name, an
  instruction card, an inbox and a notebook"), §3 (the inbox is the agent's
  main chat), §4 and §4a (the lead's sessions, parallel lead chats), §5 (the
  notebook per agent). The decision returns to the original wording of
  ADR-102 principle 2, which ADR-106 had amended.
- **ADR-109** §2: "every chat = one place + one profile version", "rights
  come only from the place", profile versions and skills per profile all
  **hold** (§13). What no longer fits is narrow: "every place has a default
  profile; its main chat runs with it" (§2.3: there is no main chat and no
  lasting place), the host chat's "one profile per start" (E11, falls with
  4 above), and "profile (with its place)" as one chip (E8: the place is
  made per chat).
- **PRINCIPLES §8 rule 7** ("agents are paused, never deleted, until stage 1
  decides what becomes of them") — not overruled; it is what binds the order
  in 6.

### 13. The profile: a choice for a new chat [O]

Decided by the operator on 2026-12-22: a new chat is created from **a
profile, a model and a harness**. The profile holds rules, tone and allowed
tools. It is fixed after the first message. It is not a running agent: no
process, no inbox, no token, no container of its own.

1. **[T] This is the profile of ADR-109 §2; this ADR adds no second
   concept.** ADR-109 already decides: a profile has versions and replaces
   the agent templates (§2.2); a chat remembers its profile version (§2.3,
   `chats.profile_version_id`, its build step V5); one source for the
   character and one versioning (§2.5, §2.6); the profile arrives
   differently per harness and MC says "loaded here / missing here"
   (§2.7); skills belong to a profile, one by one (§5); the notebook
   belongs to the profile (E4); "new chat" has a "who answers?" choice (E8,
   S3); the profile page with character, skills, tools and a history with
   "bring back" sits on the existing template page ("Changing it later").
   None of it is built on the base commit (measured: no profile table, no
   `profile_version` anywhere in the backend); today's source is the agent
   row and the `agent_templates` table.
2. **[T] What of today's agent definition goes where.**

   | Today (agent row, agent template) | Becomes |
   |---|---|
   | character text and persona (`soul_md`, `soul_persona_md`), role, name | profile version: rules and tone |
   | `skills`, `skill_filter`, `cli_skills`, `cli_plugins`, `mcp_servers` | profile version: skills, MCP servers, plugins, listed one by one |
   | `default_model` / `model` | profile: a suggestion only; the chat stores the model |
   | notebook, `memory_md` | the profile's notebook (ADR-109 E4) |
   | `tools_md`, the rendered card | output, never a source (ADR-109 §2.5) |
   | `scopes`, the token | the **place**, never the profile (ADR-109 §2.4) |
   | `dispatch_config`, runtime binding, inbox, container, workspace | not a profile: the place, or dropped in the stage of §12 |

3. **[T] "Allowed tools" narrows, it never widens.** What a chat may do is
   what its place allows **and** its profile allows. The profile's tool
   list is applied at MC's one rule point (§3.4) and handed to the adapter
   at `open` where the harness takes a tool list. So the operator's wording
   and ADR-109 §2.4 agree: a profile such as "reads and criticises, may
   change nothing" takes rights away; no profile can give a right its place
   does not have. **[G]** Holds if the harness asks MC before every tool
   use (`tool_gate`) or accepts a tool list at start (`tool_list`; measured
   for Claude Code: an allow-list at start takes effect); otherwise the
   profile is shown as "tool limit not enforced here" for that harness and
   is not offered there — never pretended.
4. **[T] Fixed after the first message.** The chat stores harness and
   profile version when the first message is accepted, in the same
   transaction; afterwards the server refuses a change of either, not only
   the view. Editing a profile later makes a new version; running chats
   keep theirs (ADR-109). A branch and a side chat inherit the parent's
   profile version.
5. **[T] Where profiles live and where they are edited.** Stored in the
   backend database as profiles with versions (ADR-109 V5) — not as files
   inside a place, which would make every place its own source. Edited on
   the profile page; every save is a new version; "bring back" is one tap.
   One built-in profile without special rules exists and cannot be
   deleted; it is the default for a new chat, then the last one used. The
   chat list does not show the profile's name (the accepted prototype shows
   none). When the agents retire (§12), each agent definition is copied
   once into version 1 of a profile (ADR-109 §2.5 already says so for the
   character), so nothing written for an agent is lost.
6. **[T] What a place per chat changes for the better.** ADR-109 §2.7 lists
   an honest limit: in a shared container, skills and MCP servers come from
   the place, not from the chat's profile. With one place per chat (§12)
   every part of the profile can arrive at chat start — assumed until the
   gate of §12.3 is measured.

### 14. No tasks in the target chat (operator decision 2026-12-22)

1. **[O]** Tasks and the task card are no longer needed: single chats cover
   the work. This reverses the operator's decision of 2026-12-05/07 for the
   task part of ADR-109: the table `goals`, `chats.goal_id`, the task
   overview and build step V4 with what builds on it are **not built**. The
   profile part of ADR-109 stays (§13).
2. **[T]** The target chat has no task card and no task section. The
   agent's own to-do list inside a chat stays: it is a view of the
   harness's list, not a task.
3. **[T]** Removing the old task core is **not** part of the chat stages.
   It belongs to the late retirement stage of §12.5, under the same order:
   the list → backup → build what replaces → pause → two weeks of measured
   non-use → the operator's separate yes → delete. Until then tasks keep
   working as built, and PRINCIPLES §8 rule 4 (the task core is frozen)
   holds without its exception.
4. **[T]** What hangs on tasks today, read in the code and counted
   read-only on the operator's installation on 2026-12-22 (23 tables carry
   a foreign key to `tasks`; 1 179 tasks, one of them created in the last
   30 days). The retirement stage settles each line; the right column is a
   proposal, not a decision, except where it says "decided":

   | What | Today | Proposal |
   |---|---|---|
   | Schedules | a job's action is `create_task` or `start_loop` (two jobs, none enabled) | a schedule starts a chat at a place |
   | Bench Studio | the orchestrator creates one task per run; 34 of 64 bench entries point at one | **decided (operator, 2026-12-22): not needed any more**, retired with the task core. The prompt library stays (`prompt_templates` with its own router; the bench tables point at it, not the other way round). The old results (64 entries, 57 with a file) are backed up first |
   | Approvals | `approvals` points at a task (247 rows, one in the last 30 days) | requests of the chat (§3) and the one approval registry of ADR-110 |
   | Loops | `loops`, `loop_rounds`, the loop runner (one loop) | open: a chat that continues, or dropped |
   | Cost and usage | `cost_events`, `model_usage_events` point at a task (no cost row does) | counted per chat and turn (§2.1); history rows stay |
   | Deliverables and files | `task_deliverables` (1 640 rows, one in the last 30 days), `reference_files`, `file_index`, `review_evidence` | files of the chat's place; old rows stay readable as an archive |
   | The task's own record | comments, events, checklist, checkpoints, dependencies, attempt audit, tags, threads, the activity feed, the comment cursor | dropped with the task; history kept in the backup |
   | Delivery and watchers | the delivery loop into terminal harnesses (§10), the task queue and runner, the task and session watchers | dropped; a chat needs no delivery |
   | The agent's current task | `agents` points at a task | goes with the fixed agents (§12) |

5. **[G] "A goal in the chat" is not decided as the replacement.** Read:
   the ACP harness has a goal mode, and its own help calls it "interactive
   only". Whether it can be started and followed over the wire, and
   whether Claude Code's print mode has anything like it, is **not
   measured**. Holds if a measurement on both harnesses shows: a goal can
   be set from MC, its progress and its end arrive as events, and stop
   ends it. That measurement comes before the stage that shows a goal in
   the chat; without it that stage shows no goal, and a long piece of work
   is simply a chat.

## Alternatives

- **Keep the harness file as the source and repair the copy** (add `rev`,
  run the sink always). Rejected: the terminal heuristics stay in the shared
  path for as long as any harness needs them, and structured ACP data keeps
  being translated twice.
- **A pure append-only event log, folded in the client.** Cleaner to replay,
  but it rewrites the meaning of every stored row and of every reader.
  Rejected for now; nothing here prevents it later.
- **The adapter calls MC directly** (HTTP push). Rejected: a second transport
  for sealed places, and loss or a retry buffer on every backend restart.
- **Convert the existing modules in place.** Rejected for the inner path:
  each step would have to keep five input paths and four writers working at
  once inside the most repaired files. Kept for the outer parts (§11).
- **A branch that points at its parent's rows instead of copying them.**
  This was the first draft. Rejected after the review: the branch changes
  with a rewound or cleared parent, loses its beginning when the parent is
  purged, and catch-up would have to mix two `rev` counters (§5.3).
- **`seq` as the position in the chat.** The first draft. Rejected by the
  measured data (§1.3).
- **A plain list of delivered message ids.** The first draft. Rejected: it
  swallows the retry of a message the harness never received (§5.2).
- **Instructions typed per chat, no profiles.** Ruled out by the operator's
  statement; nothing could be reused or brought back. **Rights on the
  profile:** rejected by ADR-109.
- **Driving Claude Code through the vendor's SDK instead of starting the
  program.** Same wire, same subscription rule; MC is written in Python and
  would ship a second copy of the program. Kept as an option if the
  undocumented switches of §9 change.

## Changing it later (ADR-093)

A harness is added, replaced or removed by its registry entry and adapter.
What the operator can change in the UI: the chat's model, effort and
permission level; remembered permissions (view, delete); a pin; a branch;
profiles and their versions on the profile page. The stage plan names, per
stage, the switch that turns it on and the way back.

## Consequences

### Positive

- "Running", "waiting for you" and "ended" are facts with one owner.
- Catch-up is one query; a restart of the backend or a dead zone loses
  nothing.
- A new harness costs one adapter; the surface needs no change.
- Message actions work the same everywhere, or are visibly not offered.

### Negative

- Two paths exist until §10 is done. The counters and the ratchet are the
  only protection against that becoming permanent.
- `rev` on every update means a client re-reads an entry when it grows.
- The journal is one more file format MC owns and must version.
- The order of a chat rests on timestamps written by adapters; an adapter
  with a wrong clock would misplace its entries. Places run on the host's
  clock today; an adapter on another machine must prove its clock first.
- A branch copies rows; a very long chat makes a large branch.
- The way back of stage 1 replaces rows the core wrote (an explicit,
  documented exception to "the record only grows"), which is why message
  actions that point at entry ids ship only after the old sink is gone.
- Claude Code in a chat rests on a vendor rule that is paused, not
  guaranteed, and on two undocumented switches (§9).

### Way back

Per stage, by its mode switch. The schema changes of the first stage are
additive (`rev`, `turn_id`, `native_ref`, `state`, `reset_rev`,
journal positions) and can stay unused. Harness files are never touched.

## Open with the operator (not assumed)

1. Whether one sign-in (to a website, to Claude Code) serves all chats or
   each new chat signs in again (§9, §12.2).
2. What a model change does when the model lives on another runtime, now
   that the program is fixed after the first message.
3. A local model under Claude Code (PRINCIPLES §8 rule 5) — not decided
   here; the rule stays.
4. Which fallback of §9 applies if a guard can no longer be met.

Still to be measured, and written above as gates: whether a goal can be
set and followed from MC on either harness (§14.5); whether the stop of §2.4
ends sub-agents of sub-agents; a fork in the middle of a running answer on
Claude Code; start time and memory of a whole place per chat, and of long
chats; the delay from journal to record and the mirror's delay with eight
places; a request that waits longer than the measured minutes.

## Amendment 1 (2026-12-22)

Worked into the text above, after the measurement of the ACP harness
(pinned version 18.14.2) and the first build step (the write function).
One sentence was wrong and is corrected. One direction changes, by a new
operator decision of the same day: tasks (§14).

| Where | Before | Now | Why |
|---|---|---|---|
| §6.1 | "a result wins over a later running line" | the last state counts, final is the last end | measured: "completed" came first, "in progress" after it, same id |
| §6.5 (new) | — | one native session = exactly one process, with a stored owner and a lock | measured: two processes on one session lose a message silently |
| §1.5, §7.1 | a separate "history epoch" | `chats.reset_rev` in the one counter, with the reader's contract | as built: one counter is enough, and it also catches a restored backup |
| §1.2 | `rev` never empty | also: strictly rising, not gapless | a change without a row takes a number |
| §6.1, §5.6 | `native_ref` "where the harness has one" | on the ACP harness: its entry id, reported by a small extension; the wire's message id is never stored | measured: the wire id is new after every load |
| §2.4 (new) | — | "stopped" only when everything the turn started has ended, with a check | measured: a sub-agent worked on after the cancel |
| §5.7 | gate open for the ACP harness | `rewind_files: no` | measured: the harness has no such function |
| §3.7, §3.8, §5.4, §12.3, §9 | gates open | closed or narrowed with the measured values | see each place |
| §14 (new), §12.5 | — | no tasks in the target chat; the `goals` part of ADR-109 is not built; removing tasks belongs to the retirement stage; "a goal in the chat" is a gate | operator decision 2026-12-22, reversing 2026-12-05/07 for the task part |

## Amendment 2 (2026-12-24): the new view is the chat

The trial of the new chat view ended. With `CHAT_CORE_MODE=on` the view of the
core is the only chat in the lists: "New chat" always begins a chat of the core
(the picker offers only agents the server marks `can_start_core_chat`: their
program writes a journal), and the chat list, the sidebar, the phone's list,
the search and the start page show only the core's chats. The start page opens
the newest core chat, or an empty "New chat", never an old one. What was before
(an agent's one endless chat, further chats of today's kind, groups, head runs)
is one page, More › "Older chats" (`/older-chats`): they open and work as
before, and what waits there is the number on that row. Links to an old chat
(notification, typed address, pinned, "last chat") still open it. Nothing is
deleted. The per-person setting `chat.view` is no longer read. With the core
not `on` (another installation) everything is as before.

## References

- ADR-103 (record), ADR-102 principle 2, ADR-106 and ADR-109 §2 (amended by
  §12 and §13), ADR-113 (cards), ADR-114 (sealed places), ADR-105 (handoff
  package, Proposed), ADR-073 and ADR-084 (the paths this replaces),
  ADR-068 and PRINCIPLES §8 rule 10 (print mode), ADR-088 (shared browser),
  PRINCIPLES §3 rules 4, 6, 10, 11 and §8 rules 5 and 7
- `backend/app/services/chat_record.py`, `transcript_chat.py`,
  `agent_chat_input.py`, `sse.py`; `docker/omp-bridge/acp_chat.py`,
  `acp_chat_events.py`, `acp_client.py`
