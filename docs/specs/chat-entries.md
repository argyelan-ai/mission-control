# Chat entries — what the ingester stores and a client reads

The ingester (`backend/app/services/chat_core/ingest.py`) turns the lines of a
[chat journal](chat-journal.md) into entries of the chat. A client gets them
from `GET /api/v1/chat-record/chats/{id}/entries` and `…/events` (what a client may ask of a chat:
[chat-commands.md](chat-commands.md)):

```json
{"id":"<uuid>","key":"tool:t-9c…:call_1","rev":41,"seq":17,"ts":"2026-12-22T14:33:45.000000+00:00",
 "sessionId":"<uuid>","turn":"t-9c…","nativeRef":"e5b2f024","event":{"kind":"tool","ts":"…", …}}
```

- **Order:** `(ts, seq)`. `rev` is only for catching up. `ts` of an entry never changes.
- **Time shown to a person:** `event.began` if it is there, else `event.ts`.
- `key` is the journal's key. A request is answered by it, and text that is still growing
  carries the key its entry will have.
- `nativeRef: null` = no fork and no rewind at this entry.
- `event.replaced` = the writer could not write the entry's last content (why, in its words). What was
  known before stays; something is missing here.
- An entry can change at any time after it was written, a step also from `done` back to `running`.

## `event` by `kind`

The fields are those of the journal line's `data`, unless named here. A kind a client does
not know is shown as its `text`, or not at all.

| `kind` | Key | Fields |
|---|---|---|
| `message`, `thinking`, `plan`, `error`, `notice` | `msg:` · `e:` · `card:` | the ones of the journal's table |
| `tool` | `tool:` | as in the journal, with the sort of step in **`tool_kind`**. `helpers[].status` also says how a helper ended after the turn. An image with `missing: true` could not be kept |
| `turn` | `turn:<id>` | `status`: `running` · `ended`; `trigger`, `message`, `attempt`, `cause`, `model`, `effort`; once ended `reason`, `stop_reason`, `code`, `detail`, `by`, `background`, `usage`, `context`, `cost`, `ended_at`. `beginning: "unknown"` = its start was lost. **Several turns can run at once** |
| `request` | `req:` | `type`: `question` · `permission`; `status`: `open` · `answered` · `declined` · `cancelled` · `expired`; what was asked; once closed `answer`, `reason`, `ended_at`. It can open again |
| `compaction` | `compaction:` | `text`, `method`, `first_kept`, `tokens_before`, `tokens_after` |
| `gap` | `gap:` | **Something is missing here.** `reason`, `lost` (how many lines, `null` = not known), `since`. It stands where it is missing: a line nobody can read has the time of the one before it |

A result is cut at 32 Ki characters (`resultTruncated`), a text at 128 Ki (`textTruncated`).

## Every value has its form

The words come from the place, but not their form. Each field has **one** check on the way in
(`backend/app/services/chat_core/values.py`), and a client can rely on it without checking again. What does not fit
becomes the nearest harmless form **with its words kept**: an object where a text belongs is written out as text, a single
thing where a list belongs is a list of one. A field that is not listed is not stored. The same holds for `live` and
for the state document.

| Kind | Always there | Fields and their form |
|---|---|---|
| `message` | `role`, `text` | text: `text`, `message` · `role`: `user` `assistant` · `origin`: `operator` `task` `nudge` `handoff` or null · number: `chars` · yes/no: `incomplete`. From MC alone: `record`, `differs`, `withdrawn`, `attachments`, and the `origin` `voice` and `request` (below) |
| `thinking` | `text` | text: `text` · number: `duration_ms`, `chars` · yes/no: `incomplete` |
| `tool` | `status` | `status`: `running` `done` `failed` `stopped` `unfinished`, any other word is `unfinished` · `tool_kind` (in the journal `kind`): the nine words of [chat-journal.md](chat-journal.md), any other is `other` · text or null: `name`, `title`, `call`, `result` · number or null: `result_chars`, `exit_code` · yes/no: `details_cut` · time or null: `ended_at` · `found`: `{matches, files}`, numbers · `input`, `details`: an object; in `input` a `command`, `path`, `url` or `pattern` is a text · `locations`: texts · `diffs`: `{path, oldText, newText}`, texts or null, `truncated` · `images`: only with a real `sha256` · `helpers`: `{id, status}` always, `status` one of `running` `done` `failed` `stopped` `interrupted`, any other is `interrupted` |
| `plan` | `items` | `items`: `{content, status}`, `content` a text, `status`: `pending` `in_progress` `completed`, any other is `pending` |
| `error` | `code`, `text`, `data` | `code`: `a-z0-9_` or null · text: `text` · number: `chars` · yes/no: `incomplete` · `data`: texts, numbers and yes/no only |
| `notice` | `code`, `text`, `data` | the same: `code`, `text`, `chars`, `incomplete`, `data` |
| `request`, a question | `message`, `schema` | `message`: a text · `counted`: `true`, the message only says how many questions there are ("Answer 2 questions"), so a client can say that in its own language; missing: show the message · `schema`: an object with at least one property of a known type, or **null**: then the question is shown and cannot be filled in · `plan_approval`: yes/no: the program asks whether a plan may be carried out. Then `message` is its sentence, and after the first line break the whole plan, as markdown · `plan_title`: text · `plan_cut`: `true`, not all of the plan is here, or the program did not say that it is; the form can then be without any choice, and declining still works; approving is then not among the choices, and a client says why · a choice in `oneOf` can have a `code` (`plan_approve`, `plan_refine`): a fixed choice of the program that a client can say in its own language; missing: show its `title` · `call`: text or null, the `call` of the step that asks it. A client leaves that step out, also after the answer: the question's own row says what was asked and answered. Only a step that failed is shown |
| `request`, a permission | `choices` | `title`, `call`: text or null · `tool_kind`, `input`: as in `tool` · `choices`: `{id, name}`, texts, and `kind`; one without a real `id` is left out, never a button. `lasts: true`: it counts for more than this one time, whatever its name says, and `covers`: `{tool, until}` for what (`tool`: text or null, `until`: `session` or null). Answered: `answer` is `{"choice": id}`. Not answered: `expired`, and `reason` says why |
| `turn` | | `trigger`: `message` `harness` or null · `cause`: `{kind, text, native_ref}`, texts · `reason`: `completed` `cancelled` `error` `interrupted`, else missing · `code`: as in `error` · text or null: `message`, `model`, `effort`, `stop_reason`, `detail`, `by`, `background` · numbers: `attempt`, and inside `usage` and `context` · `cost`: texts and numbers |

**Names that read differently than they are.** In names, titles, paths, commands, file contents and the words of a permission,
signs that change the reading direction or cannot be seen are written out: `invoice⟨U+202E⟩fdp.sh`. What somebody *says*
(`text`, `result`, a thought) keeps them, because Arabic and Hebrew need them.

## What a place cannot say

The journal lies in a folder the agent can write to. So an entry has only the kinds and fields of the
journal's table; the ingester stores nothing else, and a client can rely on it:

- `card`, `switch` and every other kind come from MC alone. An unknown kind becomes a `notice` with code
  `unknown_kind`, a message by somebody else than `user` or `assistant` one with `unknown_role`, a request
  that is neither `question` nor `permission` one with `unknown_request`. The text stays readable, nothing is dropped.
- No entry of a journal carries `source`, `teammate`, `install`, or an answer it was not given in a
  `request_closed`. `origin` is one of the list or `null`.
- `error` and `notice`: `code`, `text`, and in `data` single values for the sentence. They are the place's words:
  plain text, no links. `retryText` is not stored. A client offers "send again" for the message of the turn, by its id.
- It cannot claim that the operator said or answered something: see the next section.

## Whose words they are

What the operator says or answers is what MC wrote down before it was sent (`chat_sent_messages`, `chat_sent_answers`).
The journal only says **when** its turn began. Every message of the `user` and every answered or declined request says
in `record` where its words are from:

| `record` | What it means | What a client shows |
|---|---|---|
| `mc` | MC's own words, sender and `attachments` (`[{id, name, size, mime}]`). `differs: true`: the agent's record has other words, or another answer | the message. With `differs` a hint: "The agent's record has different words. Shown is what was sent." |
| `place` | a wake-up, a task or a handoff that the agent's own program put in, under that `origin`, never `operator` | as before |
| `before` | from before MC kept the words: it lay in a journal that was there when MC began, or its very text waited then. MC noted the length and fingerprints of each journal at that moment, so a part that was rewritten since is not old. The same for what was written while the core was switched off for a time; the time written in a line counts for nothing | the message, without a hint, or with a quiet "from before the change". **Never** "confirmed" |
| `none` | MC has no record of it: storing failed, or it came another way. Nobody knows which | a message becomes a `notice` with the code **`no_record`** and its `text`, without `role` and `origin`. A neutral line: "MC has no record of this message." **Never** say that somebody forged it |

An entry with `none` becomes `mc` when the record comes late (the database was away while the message went out), or when
its session moves to the chat that has the record; its `key` and its place stay. `state.queue` says `record` too, and
with `none` its `origin` is null. **`origin: null` means that nobody knows, never "the operator".**

- **What is settled stays.** No later line of the journal changes the text, the question or the answer of an entry with `mc`
  or `before`. With `mc` it sets `differs`, and that stays too.
- **An answer belongs to its question.** MC keeps the question as it stood in the chat when the operator answered, and
  shows that one. If the journal puts another question or another answer under the key: MC's, with `differs`. The
  `status` is that of MC's answer then. `answer` is null unless the `status` is `answered`.
- **`undelivered: true`** on a request: the operator answered, the agent could not be reached, and then the question ended. It
  has its own `status` and no `answer`. Say: "Your answer did not arrive."
- **`question_unproven: true`**: MC had no text of the question of its own when the operator answered, so the one shown is the
  agent's word. A quiet hint: "The question is shown as the agent has it."
- **`fingerprint`** on every request: MC's own, over the question and its choices, nothing else. A client sends it back with the
  answer ([chat-commands.md](chat-commands.md)). `question_unchecked: true`: the view that answered did not (today's
  view). Then nobody knows for sure that he saw this very question; a quiet hint at most.
- A question that MC has settled stays settled when the journal opens its key once more. It is in no `state.requests` then,
  and the chat does not wait for it.
- **`withdrawn: true`**: the operator took this message back, and the journal shows that it ran all the same. Say it
  beside the message: "You took this message back. The agent's record shows that it ran."
- **`origin`** of MC's own words: `operator` typed it · `voice`: the voice model wrote it for the operator, in its own words ·
  `request`: an agent wrote it and the operator approved it · `task` `nudge` `handoff` · null.
- The journal of a sealed place is defused (links, pictures) before it is stored. That alone is no `differs`.

Known limits: a journal cuts a text at 128 Ki characters, so a longer message gets `differs`; its whole text is MC's. A
message that the agent's program took without an id (its book of ids cannot be written) has a row in MC that cannot
be matched: its entry says `no_record`.

`GET …/attachments/{id}` gives a file of a message ([chat-commands.md](chat-commands.md)).

## `gap.reason`

The writer's own (`not_written` · `error` · `changed_outside`), and what the ingester found:

| Reason | What happened |
|---|---|
| `line_missing` | the numbers have a hole |
| `line_unreadable` | a line is no JSON, too long, or refused by the database |
| `file_shortened` · `file_replaced` | the file is not the one read before; it was read again from its start |
| `file_gone` | the file was there and is not any more |
| `beginning_missing` | the file does not begin with `opened` |

The session's row says `journal_incomplete` too (`chat_sessions.last_error`), which the chat list
counts like a failed import. It stays: what is missing does not come back.

## The state of the chat

`state` in every answer of `…/entries`, and a frame `state` on `…/events`: first of all when the stream
begins, then whenever it changes. The whole document each time. It comes from the chat's journals and from
nothing else; a client keeps no flag of its own for anything in it.

Every chat has one, a new one too, so that a client knows what it can do there. While no journal of the chat was read
it says so: `working`, `canStop` and `turn.status` are `unknown`, `background` is `null`. Show nothing then, not "idle".

```json
{"rev":57,"title":"…","harness":"omp","working":"yes","canStop":"yes",
 "turn":{"status":"running","turns":[{"id":"t-9c…","trigger":"message","messageId":"m-17","startedAt":"…"}]},
 "background":{"running":1,"steps":["tool:t-9c…:call_1"]},
 "queue":[{"messageId":"m-18","state":"queued","attempt":1,"origin":"operator","record":"mc","attachments":[],"at":"…","text":"…"}],
 "requests":[{"key":"req:el-3f…","type":"question","turn":"t-9c…","at":"…"}],
 "lastStop":{"turn":"t-8b…","outcome":"stopped","at":"…"},
 "model":{"confirmed":"mc-openai/x","requested":null},"effort":{"confirmed":"high","requested":null},
 "mode":{"value":"default","options":[{"value":"plan","name":"Plan"}]},"options":[…],"settingsFrom":"chat",
 "context":{"used":9639,"size":1048576,"usedPct":0.9,"at":"…"},
 "adapter":{"alive":"yes","heardAt":"…","version":"18.14.2"},"record":{"complete":true},
 "capabilities":{"cancel":"yes","queue":"adapter","messageIds":true,"open":true,"attachments":["file","image"],
                 "attachmentLimits":{"bytes":26214400,"count":20}},"canSend":true,"paused":false}
```

| Field | Answers |
|---|---|
| `title` | what the chat is called: the name a person gave it, else the title of its program, else the beginning of the first message of the operator that has content (60 characters, without markdown; never a command, code, or a message that carries a secret; a link is its site), else the name of its file. A bare opening ("hey", "Guten Morgen") has no content: it names the chat only while nothing better was said, and gives way once, to the first message with content; after that the title stays. `null`: nothing yet, the client says "new chat" in its own language. An agent's own chat is called like the agent. What a task, the voice or a request said never names a chat. The chat list, the header and the search say this one title (the list carries it in `title`; where it is `null` the list says "{agent} · chat {n}" and the header says the same) |
| `working` | **Does anything of this chat still work?** A turn, one the harness began itself, or a helper after the reply. `yes` · `no` · `unknown` |
| `canStop` | is there something Stop would end: the same three words |
| `turn.status` | `unknown` (no journal was read yet; **never shown as idle**) · `idle` · `running` · `waiting` (a request is open) · `stale` (a turn is open, and nothing was heard for 100 s). `turn.turns`: the open ones, oldest first; there can be several |
| `background` | helpers at work, also while a turn runs, and the `key` of the steps that started them |
| `queue` | messages that are no entry yet, from the moment MC accepts one, with its `attachments`. `accepted`: nobody knows more yet · `starting`: taken, its turn has not begun · `queued`: waits behind a turn · `lost`: the agent never got it, a restart dropped it; it stays until it is sent again or taken back. `reason` says why, when MC knows: `cancelled` = stopped before the agent had it. `text` is a preview, cut at 4 000 characters (`chars` = its length): never send it again ([chat-commands.md](chat-commands.md)) |
| `notOpen` | the chat's program does not start: `{since, reason, nextTry}`, else null. `reason`: a code (`process_exit`, `chat_open_failed`). `nextTry`: when it is tried again by itself, null = nobody does until somebody writes. Never beside a message that is at work. A chat that has never opened has it too: MC reads it from its agent's program, and the stream looks every few seconds while a message waits there. With `chat_open_failed` the program has given up, and those messages are `lost`; else they wait. The note is gone once the chat opens, so MC asks the program about each of them at once and writes its word into its record (the program records them as lost before it writes the note). A message MC handed over and of which nothing has a trace for 20 s is asked after the same way, then at most once a minute, also while the journal's queue shows it or MC noted `queued`: the clock says when to ask, the program what became of it. A word about an older attempt than the one under way is not taken |
| `requests` | the open ones, by the `key` of their entry |
| `lastStop` | the last Stop. `stopped`: confirmed, nothing works on · `incomplete`: not confirmed, something may work on · `unknown`: this harness cannot tell. `turn: null`: only helpers were stopped. `null` once a new message has begun a turn |
| `model`, `effort` | `confirmed`: what the harness reported, the only one to show as the state. `requested`: what MC knows was asked for, `null` where MC keeps nothing (effort, today). In a chat that has not begun: the model it will run |
| `mode`, `options` | the harness's settings with their choices, as it named them. What is not there is not offered |
| `settingsFrom` | who says `model`, `effort`, `mode` and `options`. `chat`: this chat's program · `agent`: it starts with the first message; this is what the agent's last new chat began with. When that ran another model than this chat will, `confirmed` and the `value`s are `null` and only the choices are there: show `model.requested` then · `null`: nobody has said anything |
| `context` | the reading after the last turn that had one, and when that was |
| `adapter` | is the program that writes the journal there? `no`: it said that it ended |
| `record.complete` | `false`: something of this chat is missing, see the `gap` entries |
| `canSend` | whether **this reader** may write here: an admin, the chat is not archived, and its agent exists. `false`: no field and no send button. The server decides on its own with every command |
| `paused` | `true`: this chat stands still, because the chat core writes it and is switched off. What is shown is old, and sending is refused (`chat_paused`). Say so for as long as it is `true`, keep the text in the field, and offer no sending. Stop and taking back still work |
| `place` | only in a chat with a computer of its own (ADR-121), from MC's notes, never by asking that computer. `state`: `new` (made with the chat, never started; "starts with your first message") · `starting` · `on` · `paused` (sleeps, wakes at once) · `off` (files and programs stay, the next message starts it) · `failed` (does not start; what waits stays and can be sent again) · `disabled` (places are switched off: read only, sending is refused `place_off`) · `gone`. `waiting`: how many messages MC holds for it and has not handed over. `full`, `working`: only while something waits and it is `new`, `off` or `failed`, else `null`: `working` computers hold a slot, `full` = none is free, so it waits for one; the number is as old as the last look (a change of this chat's own computer is told at once, one of another chat's at the next look, every 15 s). `disk`: `"low"` while something waits and it is `new`, `off` or `failed` and the host or Docker disk is below its limit, `"unknown"` when that cannot be read (no start either), else `null`; `full` is reported as it is then. `github`: may it read the GitHub key. `renewedAt`: when its computer was last made new (a renewal, or one that was gone), `null` = never since its first start: **programs installed before that time are gone**, say so to whoever comes back after it. `installing`: `{since}` while `mc install` runs in it, else `null`. A new chat that will get one says `{"state":"new","waiting":0,…}` |
| `capabilities` | what this chat can do, declared by its adapter (ADR-117 §9). `cancel`: `yes` (with everything the turn started) · `turn-boundary` · `no`. `queue`: `native` · `adapter` · `no`. `messageIds`: its program confirms a message by its id; only such a chat is for a client of these pages. `attachments`: the kinds of files, `attachmentLimits`: the size of one and the number per message. `null` = not declared. A client follows these words, never `harness` · `open`: does the program that runs now know `POST /open` |

**Unknown is an answer, and there are two of them:**

- **Unknown while nothing is open is normal.** A quiet chat writes nothing, so after 100 s `adapter.alive` is
  `unknown`. That is no fault: show nothing about it.
- **Unknown while something should be working is worth a word.** `turn.status: "stale"`, or `working: "unknown"`:
  a turn or a helper was at work and has not been heard of for 100 s, or a Stop could not be confirmed. Say
  that it is not known, neither "working" nor "done". In a sealed place this also comes when a helper has long
  ended after the reply: nobody there reports it.

`rev` grows with every real change of the document, out of the chat's one counter. A sign of life does not
raise it, and neither does time: `stale` can come with the `rev` you have. **Take every document whose `rev` is
not smaller than the one you hold.**

## The half-written answer

A frame `live` on `…/events`, for a chat that has a state: before the first `caught_up` if a turn is open, then
about four times a second while it changes. Everything that is not finished, each time:

```json
{"parts":[{"key":"e:t-9c…:2","turn":"t-9c…","ts":"…","event":{"kind":"message","role":"assistant","text":"Half of the ans"}}]}
```

- `event` looks like that of the entry it will become, and `key` is that entry's key.
- `message` and `thinking`: show the part as long as there is no entry with its key. `tool`: its entry is there
  since the step began; the part has the newer output while the entry says `running`.
- `tool` with **`status: "writing"`**: the model is still writing the input of a step that has not begun: `name`, `input` with only the
  `path`, or null while it is not known, and `chars`, how much of the input there is (an emoji counts 2), never what. It comes from a second on, at most
  once a second. The key is the one of the step's entry, which takes its place. No entry ever has this status.
- A frame replaces the one before it. An empty list: nothing is growing any more.
- It has no id and is never stored. After a reconnect it comes again.
- A chat without a state gets the events of today's chat streams instead (`chat_event`), never both.

## The chat list's live line

`GET /api/v1/chat-record/chats/live` answers for all chats of the signed-in person at once, so the chat list can
say what an agent does right now. Read only, same visibility as `GET /chats`. Static path: it stands before the
routes with a chat id.

```json
{"chats":[{"chatId":"<uuid>","agentId":"<uuid>","main":false,"working":true,"waiting":false,
           "step":{"kind":"read","target":"prices.csv"}}]}
```

- **Only chats that work or wait.** `working` is the state document's `working: "yes"`, `waiting` its
  `turn.status: "waiting"`. A quiet chat, a stale one (`unknown`) and a chat of which nothing is known are not
  listed: the list shows no line for them. After a turn ends, a stop or a crash, the chat is gone at the next
  look; no file is trusted that the state does not call open.
- **`step` is what really runs.** It comes from the newest part in the session's open file (`live.py`) that
  belongs to an open turn of the state document. A finished part, a part of another turn, a missing, unreadable
  or large file (over 512 KiB), or a chat that waits for the person: `step: null`. The view then says "Works".
- **`kind`:** `read`, `edit`, `delete`, `move`, `search`, `execute`, `fetch`, `other` (the tool kinds of the entry;
  a tool of the sort `think` and a step whose input is still being written are `other`), `agent` (the step started
  a helper that still runs), `think` (the model is thinking), `say` (the model writes its answer), `compact` (the
  open turn began with the command `/compact` and has no summary yet; it wins over every other step). The list then
  says "compacting" in the place of "working"; no step stands under the title,
  the row keeps its normal second line. The rule is the one the chat view uses
  (`timeline.ts`), so both say the same.
- **`target`:** only for `read`, `edit`, `delete`, `move`: the last part of the path, at most 80 characters, cut with
  `…`. Never a command, a pattern, an address or a whole path. Otherwise `null`.
- **Without the chat core** (`CHAT_CORE_MODE` `off` or `shadow`) or with the record off: `{"chats":[]}`, never an
  error. One chat whose file cannot be read never breaks the others; it has `step: null`.
- **Cost:** one query for the chats, one for the agents of the working ones, one listing of an agent's journals, and
  one small file per working chat that has an open turn.

