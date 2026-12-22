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
| `gap` | `gap:` | **Something is missing here.** `reason`, `lost` (how many lines, `null` = not known), `since` |

A result is cut at 32 Ki characters (`resultTruncated`), a text at 128 Ki (`textTruncated`).

## Every value has its form

The words come from the place, but not their form. Each field has **one** check on the way in
(`backend/app/services/chat_core/values.py`), and a client can rely on it without checking again. What does not fit
becomes the nearest harmless form **with its words kept**: an object where a text belongs is written out as text, a single
thing where a list belongs is a list of one. A field that is not listed is not stored. The same holds for `live` and
for the state document.

| Kind | Always there | Fields and their form |
|---|---|---|
| `message` | `role`, `text` | text: `text`, `message` · `role`: `user` `assistant` · `origin`: `operator` `task` `nudge` `handoff` or null · number: `chars` · yes/no: `incomplete` |
| `thinking` | `text` | text: `text` · number: `duration_ms`, `chars` · yes/no: `incomplete` |
| `tool` | `status` | `status`: `running` `done` `failed` `stopped` `unfinished`, any other word is `unfinished` · `tool_kind` (in the journal `kind`): the nine words of [chat-journal.md](chat-journal.md), any other is `other` · text or null: `name`, `title`, `call`, `result` · number or null: `result_chars`, `exit_code` · yes/no: `details_cut` · time or null: `ended_at` · `found`: `{matches, files}`, numbers · `input`, `details`: an object; in `input` a `command`, `path`, `url` or `pattern` is a text · `locations`: texts · `diffs`: `{path, oldText, newText}`, texts or null, `truncated` · `images`: only with a real `sha256` · `helpers`: `{id, status}` always, `status` one of `running` `done` `failed` `stopped` `interrupted`, any other is `interrupted` |
| `plan` | `items` | `items`: `{content, status}`, `content` a text, `status`: `pending` `in_progress` `completed`, any other is `pending` |
| `error` | `code`, `text`, `data` | `code`: `a-z0-9_` or null · text: `text` · number: `chars` · yes/no: `incomplete` · `data`: texts, numbers and yes/no only |
| `notice` | `code`, `text`, `data` | the same: `code`, `text`, `chars`, `incomplete`, `data` |
| `request`, a question | `message`, `schema` | `message`: a text · `schema`: an object with at least one property of a known type, or **null**: then the question is shown and cannot be filled in · `plan_approval`: yes/no |
| `request`, a permission | `choices` | `title`, `call`: text or null · `tool_kind`, `input`: as in `tool` · `choices`: `{id, name}`, texts; one without a real `id` is left out, never a button |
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
- What it still can claim: that the operator said something (`msg:`) or answered. That ends when MC writes
  those entries itself (ADR-117 §5.1).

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

`null` = no journal of this chat was read, and MC holds no message for it. **Nothing is known then**: show nothing,
not "idle". Once MC holds a message there is a document, and what it does not know says so: `working`, `canStop` and
`turn.status` are `unknown`, `background` is `null`.

```json
{"rev":57,"title":"…","harness":"omp","working":"yes","canStop":"yes",
 "turn":{"status":"running","turns":[{"id":"t-9c…","trigger":"message","messageId":"m-17","startedAt":"…"}]},
 "background":{"running":1,"steps":["tool:t-9c…:call_1"]},
 "queue":[{"messageId":"m-18","state":"queued","attempt":1,"origin":"operator","at":"…","text":"…"}],
 "requests":[{"key":"req:el-3f…","type":"question","turn":"t-9c…","at":"…"}],
 "lastStop":{"turn":"t-8b…","outcome":"stopped","at":"…"},
 "model":{"confirmed":"mc-openai/x","requested":null},"effort":{"confirmed":"high","requested":null},
 "mode":{"value":"default","options":[{"value":"plan","name":"Plan"}]},"options":[…],
 "context":{"used":9639,"size":1048576,"usedPct":0.9,"at":"…"},
 "adapter":{"alive":"yes","heardAt":"…","version":"18.14.2"},"record":{"complete":true},
 "capabilities":{"cancel":"yes","queue":"adapter","messageIds":true,"attachments":["file","image"],
                 "attachmentLimits":{"bytes":26214400,"count":20}}}
```

| Field | Answers |
|---|---|
| `working` | **Does anything of this chat still work?** A turn, one the harness began itself, or a helper after the reply. `yes` · `no` · `unknown` |
| `canStop` | is there something Stop would end: the same three words |
| `turn.status` | `unknown` (no journal was read yet; **never shown as idle**) · `idle` · `running` · `waiting` (a request is open) · `stale` (a turn is open, and nothing was heard for 100 s). `turn.turns`: the open ones, oldest first; there can be several |
| `background` | helpers at work, also while a turn runs, and the `key` of the steps that started them |
| `queue` | messages that are no entry yet, from the moment MC accepts one, with its `attachments`. `accepted`: nobody knows more yet · `starting`: taken, its turn has not begun · `queued`: waits behind a turn · `lost`: the agent never got it, a restart dropped it; it stays until it is sent again or taken back. `text` is a preview, cut at 4 000 characters (`chars` = its length): never send it again ([chat-commands.md](chat-commands.md)) |
| `requests` | the open ones, by the `key` of their entry |
| `lastStop` | the last Stop. `stopped`: confirmed, nothing works on · `incomplete`: not confirmed, something may work on · `unknown`: this harness cannot tell. `turn: null`: only helpers were stopped. `null` once a new message has begun a turn |
| `model`, `effort` | `confirmed`: what the harness reported, the only one to show as the state. `requested`: what MC knows was asked for, `null` where MC keeps nothing (effort, today) |
| `mode`, `options` | the harness's settings with their choices, as it named them. What is not there is not offered |
| `context` | the reading after the last turn that had one, and when that was |
| `adapter` | is the program that writes the journal there? `no`: it said that it ended |
| `record.complete` | `false`: something of this chat is missing, see the `gap` entries |
| `capabilities` | what this chat can do, declared by its adapter (ADR-117 §9). `cancel`: `yes` (with everything the turn started) · `turn-boundary` · `no`. `queue`: `native` · `adapter` · `no`. `messageIds`: its program confirms a message by its id; only such a chat is for a client of these pages. `attachments`: the kinds of files, `attachmentLimits`: the size of one and the number per message. `null` = not declared. A client follows these words, never `harness` |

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
- A frame replaces the one before it. An empty list: nothing is growing any more.
- It has no id and is never stored. After a reconnect it comes again.
- A chat without a state gets the events of today's chat streams instead (`chat_event`), never both.
