# Chat commands — what a client may ask of a chat

The other half of [chat-entries.md](chat-entries.md): there a client reads a chat, here it acts on it
(ADR-117 §8). Every command names a **chat**, never an agent.

Client: `frontend-v2/src/lib/chatCore/transport.ts`, `session.ts`. Backend: `backend/app/routers/chat_commands.py`,
`backend/app/services/chat_messages.py`. For development `frontend-v2/scripts/chat-dev/server.mjs` answers too.

All paths under `/api/v1/chat-record/chats/{chat}`. Access as for `…/entries` (a chat that is not yours to see, or
deleted, is `chat_gone`), and on top of it **admins only**. An archived chat can be read but takes no command.

**For which chats:** those whose program confirms message ids, `capabilities.messageIds: true` in the state. The program
that **runs now** says so, not what its harness is declared to do: an agent's image can be older. All others stay with
today's view. A client has no second rule for them.

## The rules for every answer

1. **A command says that it was taken, not what became of it.** What became of it comes as an entry or in the state
   document. The exception are texts that come back (`DELETE`, `cancel`): they are nowhere else any more.
2. **An answer below 500 is certain, no answer is not.** A 4xx means: nothing was done, and `reason` says why. A 5xx,
   a timeout or a broken connection means: nobody knows. A server that cannot tell answers 503, never 4xx.
3. **Unknown stays unknown.** When only the *question* about a message is refused or fails (401, 429, 5xx), the message
   is "not confirmed", never "not sent".
4. **Every refusal has a code from the table below**, as `{"detail": {"reason": "<code>"}}`. Length and form are
   checked by MC, so no 422 comes without one. A client shows "refused" and the code for one it does not know. Only
   401, 403 and 429 can come without a `reason`: they come from in front of the routes.
5. **A 404 with a `reason` speaks about the chat or the message. One without means that this server does not know the
   command** (an older one), never that the chat is gone.

## A message and its words

| Word | Meaning | Take it back |
|---|---|---|
| `accepted` | MC has it; nobody knows more yet | the chat's program decides |
| `queued` | it waits behind a turn | yes |
| `starting` | its turn is about to begin | the chat's program decides: completely back, or `already_running` |
| `handed_over` | the agent has it | `already_running` |
| `ended` | its turn is over; `reason` says how | `already_running` |
| `lost` | the agent never got it | yes |
| `withdrawn` | taken back, **for good**: this id never runs | it is; the text comes again |
| `dismissed` | nobody can tell whether the agent got it, and the operator has seen that | `outcome_unknown`, with the text |

`delivery` in the answers below is `{"state": <word>, "attempt": 1, "reason"?: "…"}`.

**From the moment a message is accepted it is in `state.queue`**, from MC's own table, and it leaves the queue when it
is an entry or was taken back. After a Try again the entry of an earlier attempt does not count: where the journal writes turns (an earlier attempt has one), the new attempt stays in the queue until a turn of that attempt has begun. So the state document exists as soon as MC holds a message of the chat; what else is
not known there is `unknown` ([chat-entries.md](chat-entries.md)). Until the device that sent it sees it there, it shows its own bubble.
A message that stays `accepted` for a minute: the client asks for it (`GET`). Only then the server asks the chat's
program, and what it hears stands in the queue afterwards.
**The text in `state.queue` is a preview** (`chars` = the full length): never send it again, never put it into the field.

### `POST /messages`

```json
{"messageId": "<uuid>", "text": "…", "attachments": ["<attachment id>"]}
```

The client makes the id before anything leaves the device and never uses it for other words: a message with new words
is a new id. `text` may be empty if there is at least one attachment. An attachment is a file of the chat's agent, also
one that was uploaded in another of its chats.

Before the message leaves, each file is copied into the working folder of the chat's place, and the agent gets one line
per file after the words: `[Attachment: <path as the agent sees it> | name "<original name>" | <type> | <size> | the file
lies at this path and is readable]` (ADR-119). A file that is gone is `attachment_unknown`, one whose copy cannot be made
is `attachment_not_delivered`; a place without such a folder refuses files with `attachments_unsupported`, already
when the file is attached. Nothing is stored or sent then. The type in the line is a plain `type/subtype` or
`application/octet-stream`.

- **200** `{"messageId": "…", "duplicate": false, "delivery": {…}}`: accepted.
- **200** with `duplicate: true`: the server has this id, and **nothing was sent again**, whatever became of it: also
  when it is `lost` or its turn broke off. For a request that is repeated because its answer was lost. Only
  `POST …/again` starts a new attempt.
- **201** `{"messageId": "…", "duplicate": false, "newChat": {…}}`: `/new` or `/clear`. A new chat is open, as in the chat list; the
  one it was typed in stays as it is. The client goes there and drops its bubble. The same id again names the same chat.
- **409** `message_id_conflict` · `message_withdrawn` · `queue_full`; **422** `empty` · `too_long` · `bad_text` ·
  `attachment_unknown` · `install_blocked` · `session_command_blocked`.

A chat with a place of its own (ADR-121) is the same, with these differences. The message is stored first; then
the place is started or woken, and only then are its files copied into its folder. When the place is not ready, the answer is **200** with the message stored and
`"place": {"status": "waiting" | "deferred" | "failed" | "disabled", "reason"?, "working"?}` beside the delivery:
`waiting` (all places are working; `working` says how many) and `deferred` (MC or Docker cannot start it now, its daemon
does not answer: `daemon_unreachable`, or an earlier message of the chat went to the place and nobody knows yet whether it
arrived: `earlier_waiting`; or the place was busy with another command for longer than a send waits, 30 s, or the client
went away meanwhile: `lock_wait`) leave the message with MC, and it goes out by itself, once and in its order, as soon as the
place can take it; after `failed` and `disabled` it is `lost` (`place_failed`, `place_off`) and can be sent again. A place that is gone answers **404** `chat_gone`, and the message is not kept (an attempt of
`again` goes back to what it was).
Whoever reaches the place sends everything that waited before, oldest first, so a later message never overtakes an
earlier one: only a certain "no" for an earlier one (it is `lost` then) lets the next one go. A place whose daemon
keeps no message ids gets only the message that is sent, and only when nothing earlier waits (`earlier_unproven`):
an earlier one may have reached it already, and would run twice. With places switched
off, a chat that has a place refuses to send with `place_off`, and nothing is stored; an id the server has
already is answered as a duplicate, as everywhere. What waited when they were switched off is `lost` with `place_off`
within a minute (MC's round), and can be taken back; so is what waits for a place that is gone (`place_failed`).
A place whose daemon does not answer for ten observed minutes is turned off; what waits stays with MC the first time
and goes out when MC's round starts the place again. What still waits when it is silent a second time, after that start, is
`lost` with `place_silent`, and can be sent again. A silence whose turn off is refused (an install, Docker) counts for
nothing.
One of them that MC had begun to hand over may have run (its note of the answer may be lost): it is taken back only
with `outcome_unknown` and its text, never for certain, and it can be sent again (its daemon answers a repeat of a
message it ran as a duplicate). The same holds for one MC gave up because its file cannot go any more.

### `POST /messages/{id}/again`

"Try again", without a body: the server uses the words and files it has. For a message that is `lost`, or whose turn
broke off (`turn.reason` `error` or `interrupted`, `stop_incomplete` aside). It keeps its place in the chat and gets the next
`attempt`. After an answer without a word (`empty_turn`) the turn is done; asking once more is a new message.

- **200** like `POST /messages`; `duplicate: true` when it is on its way or done.
- **404** `message_unknown` · **409** `message_withdrawn` · `queue_full` · **422** `attachment_unknown` (a file is gone).

### `GET /messages/{id}`

Asked after a send without an answer.

- **200** `{"messageId": "…", "delivery": {…}}`: the server has it.
- **404** `message_unknown`: the server is **certain** that it never accepted this id. The client says "not sent".

### `DELETE /messages/{id}`

Takes a message back that the agent does not have.

- **200** `{"messageId": "…", "text": "…", "attachments": […], "origin": "operator"}` with the **full** text. It can be repeated: the same
  answer comes again.
- **200** for an id the server does not know: the chat's program is asked, and what it had of the text comes back,
  empty when it does not know the id either. Both remember it as `withdrawn`. So throwing away a message that failed
  sends this too, and a request that arrives late cannot surprise anybody.
- **200** also for a `lost` message while the program is away, or when no program can run the chat any more (its agent is
  gone or has another harness): the server gives back what it has. Not for one of a chat's own place that MC had begun
  to hand over and then lost by itself (`place_off`, `place_failed`, `place_silent`, a file that cannot go): that one is
  `outcome_unknown`.
- **409** `outcome_unknown`, when nobody knows whether the agent got the message: no program can run the chat any more, or
  the one that runs does not know the id and that proves nothing (one before it kept no ids). Also for a message of a chat
  whose own place sleeps that MC already began to hand over (its note of the answer may be lost: the place can have run
  it). MC's next round asks the place and notes what it says. Only a message MC never tried to hand over is taken back
  for certain while the place sleeps.
  It is not taken back, but **the whole message stands beside the code**, as in the answer above:
  `{"detail": {"reason": "outcome_unknown", "messageId": "…", "text": "…", "attachments": […], "origin": …}}`. The client can put it into
  the field and says that the agent may have it already.
- `chars` beside the text, with 200 or 409: the server never had more than this beginning, and the whole text had so many
  characters. The client says that it is cut. Only for a message that was sent before the server kept the words.
- **409** `already_running`: the agent has it. **409** `unsupported`: this chat's program cannot take one back.
- **503** `agent_unreachable`: nobody can say, so it is **not** withdrawn. Ask again later. Also when a chat's own place
  was busy with another command for too long.

### `POST /messages/{id}/dismiss`

"I have seen it", for a message whose `DELETE` says `outcome_unknown`, without a body. It leaves `state.queue`, and its word is
`dismissed`. The server never hands it to an agent again; `DELETE` still has its text, and takes it back for certain if the
program that had it is there again. If the journal shows one day that it ran, its
entry is there like any other. **The server does not check that anybody has seen the text.** The client sees to it: it sends
`DELETE` first, shows the text, and offers this only then.

- **200** `{}`, however often.
- **409** `unsupported`: somebody can tell: the chat's program knows the message or proves that it never came, or the
  message is `lost` for certain or taken back (a `lost` one whose `DELETE` says `outcome_unknown` can be dismissed). Use `DELETE`. **503** `agent_unreachable`: the program does not answer; try again.
- **409** `too_early`: less than a minute ago it was sent, and it can still arrive. Try again then.
- **409** `already_running`: its entry is in the chat. **404** `message_unknown`.

### `POST /attachments`

One file as `multipart/form-data`, field `file`, before the message is sent.

- **201** `{"id": "…", "name": "a.png", "size": 1234, "mime": "image/png"}`. The message names the `id`.
- **413** `too_large` · **415** `unsupported_file` · **422** `empty_file`.

`capabilities.attachmentLimits` has the size of one file and the number per message. A file that no message has named
within 24 hours goes; its id is `attachment_unknown` then. `state.queue` and the message's entry carry
`attachments: [{id, name, size, mime}]`.

**Before the chat exists** (the New chat view, `…/chat-record/new-chat/{agent}/…` with `state`, `commands`, `files`
and `attachments`): an upload is filed by the agent. While places are on, the chat its first message makes can get a
place of its own (`place.own` of the create). Then these routes answer as that chat will before its place has started:
the settings are only what there is to choose from (the place begins no chat the way the agent's last one began), `commands` is an
empty list (the place runs the same program without the agent's own skills and MCP servers), and `files` is **404**
`no_workspace`. The first message of such a chat takes over the files it names that are drafts of that agent and that
no message of the agent's chats names: from then on they are the place's. Of two chats that name one draft at once,
one gets it; the other hears `attachment_unknown`. A refusal before the message is stored leaves the file with the
agent, and the next try takes it again; after that, a certain "no" leaves it a draft of the place.

### `GET /attachments/{id}`

A file that a message of **this chat** names, for whoever may read the chat (no admin needed, archived chats too).

- **200**: the file. PNG, JPEG, GIF and WebP can be shown in the page. **Everything else is a download only**
  (`application/octet-stream`), svg and html above all. A client takes it for a picture only when `mime` is one of the four.
- **404** `attachment_unknown`: no message of this chat names it, or it is gone. Before a message has named it, a client
  shows the file it has itself.

It is gone with the message: at once when the chat is deleted or cleared, from the disk 30 days later, unless another
chat's message names it too.

### When something dies in between

The server keeps this order: **1** the message is on its disk → **2** it goes to the chat's program → **3** that has
it on its disk → **4** the answer → **5** the server notes it. **Nothing is ever sent again on its own.**

| What dies | What the client gets | What `GET /messages/{id}` says afterwards | Did the agent get it? |
|---|---|---|---|
| the server before 1 | no answer | 404 `message_unknown` | no |
| the database during 1 | 503 `not_stored` | 404, or the message if it was stored after all | no |
| the server between 1 and 2 | no answer | `accepted` for a minute, then `lost` (unless the chat shows its entry) | no |
| the chat's program before 3 | 503 `agent_unreachable` | 503 while it is gone, then `lost` | no |
| the chat's program after 3, before the turn | 503 | `lost` | no |
| the chat's program after it handed it over | 503, or 200 before | `ended`, `interrupted` | yes, perhaps in part |
| the server between 3 and 5 | no answer | what the program says | yes |
| the database at 5 | 200 | what the program says | yes |
| anything, and the program confirms no ids (an older image, also one that ran only for a moment in between) | 503 or no answer | `accepted`, for good | nobody can say, so it is never handed over again, also not by a newer program: that says since when ids are kept |

After `lost` and `interrupted`, "try again" is a new attempt. In every other case it is a `duplicate`.

Two rare cases in which "try again" can still run a message twice, known and accepted:

- today's view sends, the chat's program cannot write its book of ids, the server's database is gone at the same moment,
  and then the answer is lost too: nobody could write down that the message went without an id.
- an older image ran in between, and the clock was set back meanwhile: "since when ids are kept" is then too early.

What crosses without anything dying:

| What happens at once | What comes of it |
|---|---|
| the same id sent twice | one attempt. The second answer is `duplicate`. Is the first one refused, that is its answer, and the message stays, `lost` with the reason `refused` |
| "try again" on several devices | one attempt, the others get `duplicate` |
| sent and taken back | the chat's program decides: it runs and `DELETE` says `already_running`, or it never runs and `DELETE` has the whole text |
| taken back in today's view | it leaves `state.queue` as `withdrawn` |
| the chat is cleared | the words go with their entries, 30 days later; what was sent before and began after the clear stays |
| the agent gets another harness, or is deleted | `DELETE` still gives the whole text: with 200 when the message was `lost`, beside `outcome_unknown` when nobody knows |
| a `lost` message is taken back on one device and sent again on another | one of the two. `DELETE` says 503 when it came second and the program does not answer |

## While something works

### `POST /cancel`

`{}`, or `takeBack`, `others`, `stopId` and `turn`, as in `{"takeBack": true, "stopId": "<uuid>"}`. **Stop comes first and is one call.** It ends everything of the chat that works: the
running turn, and helpers that work on after the reply (`state.canStop`). With `takeBack` it then takes the waiting
messages back, so that none of them begins the next turn.

- **202** `{"withdrawn": [{"messageId", "text", "attachments", "origin"}], "kept": ["<id>"]}`: the stop is under way. That it is over the client learns
  from the turn entry and `state.lastStop`; until then it says "stopping". Of two devices that press Stop only
  one gets the texts, the other an empty list.
- **`takeBack` as a list of ids**, `{"takeBack": ["<id>", …]}`: only these messages come back in `withdrawn`, the ones this device
  wrote. Every other message that waits is **`lost` with `reason: "cancelled"`**: it stays in `state.queue` on every device as not
  sent, and can be sent again under its id or taken back. The answer names them in `lost`. An id that does not wait any more is no error. `true` keeps its meaning: all of them come back.
- **A Stop concerns what was there when it was pressed.** Beside its own ids a client sends **`others`**, the ids of the others' messages it
  showed as waiting at that moment: only these are lost. An id is what stands behind `msg:` in the message's key, so a message that came
  without an id of its own is named too (`local-…`). **A Stop always stops:** an entry of either list that cannot be read, and what comes after the
  first 200, is left out, and `ignored` says how many. Only a request that is broken as a whole is 422. A message in **neither** list was written later. It is left alone and
  runs when the stop is over, also when the stop itself goes out late. A listed one that is still on its way to the agent is treated as
  listed when it arrives. Without `others`, every message that is not in `takeBack` is lost; `others` without such a list is 422. An agent's
  image from before this ignores `others`. The agent's program remembers the ids that are still on their way for a minute and in memory only:
  when it is started anew in that minute, such a message runs. When its disk is full, an own message can come back in `kept`: it still
  waits, and runs before what was written later.
- A Stop never starts anything: what one Stop holds is set going by a person's message after it, not by another Stop that does not know it. Once a held one has begun because
  of such a message, the rest follows, also when the message is taken back then: somebody did set it going, and sees it run.
- What a person writes while the stop is still at work runs after it, and needs no second message. What was held before runs first.
- **`turn`**: the id of a turn (`state.turn.turns[].id`). The stop counts only while that turn runs, and the agent's program decides that in
  the same step as the stop. **409** `turn_over`: it was over already, and nothing was touched, no waiting message either. For a stop that was
  pressed without a connection and is sent later. **409** `turn_not_alone`: the agent began that turn by itself and works on a message beside
  it. The agent's program has one stop for both, so nothing was touched; a stop without `turn` ends both. **409** `unsupported`: this chat cannot tell its turns apart (another harness, or an older image),
  and nothing was stopped. **With a list in `takeBack` the lists count all the same**, because what they name was there at the press. When there is
  nothing to stop the answer is then **200** `{"stopped": false, "reason": "turn_over"|"turn_not_alone", "withdrawn", "kept", "lost"}`, and
  what runs now is left alone. A client sends `turn` from its first try on: a stop without it that arrives late breaks off the next answer.
  An agent on an older image answers 409 then and has touched nothing.
- **409** `nothing_running`: no error for the client. The server says it only when the state **and** the agent say so,
  and nothing waits that was to be taken back. A chat whose own place sleeps (ADR-121) runs nothing: a Stop without
  `takeBack` says this and touches nothing, so what waits with MC goes out as before. With `takeBack`, a message MC
  already began to hand over is in `kept`, neither taken back nor lost: the place may have run it.
- **No answer:** the texts may be taken back without any device having them. The client sends `DELETE` for each message
  it saw waiting; that brings the text again, however often.
- `kept`: these could **not** be taken back and still wait, held by the stop: its program is too old for that, or it
  could not write it down. One whose turn has begun is never in it. They stay in `state.queue`; the client says so and never drops them.
- **`origin` on every item that comes back**: who wrote it (`operator` · `voice` · `request` · `task` · `nudge` · `handoff`), `null` = nobody
  knows. Only `operator` belongs into the field by itself. Every other text is shown beside it, for copying.
- A `messageId` can be `null` in `withdrawn`: the message was sent without one (today's view with the chat core off, or
  something the agent's own side put in). Its `origin` is null too, and its text is in this answer and **nowhere else**: the
  client shows it for copying, and cannot ask for it again.
- **The same stop can arrive twice**, because a browser repeats a request by itself when the connection drops. So the
  client sends **`"stopId": "<uuid>"`**: a new one for every tap, the same one when it repeats a request itself. A stop
  with an id is carried out **once**, and its id is on the server's disk before the chat's program is asked:
  - The same id again gets the first answer, with the same texts, for a day. It waits up to 20 seconds while the first
    one is still under way, and it **never stops anything**, also not what has begun since.
  - **503** `not_stored`: the id could not be stored, so nobody was asked and nothing was stopped.
  - **503** `stop_unknown`: the first one began, and nobody knows its outcome (the server died in between, or the
    program did not answer, or the database went away after the stop). Never `nothing_running`. Beside the code can stand
    `withdrawn` and `kept`, as in the 202: texts the server had in its hand and could not store. The client treats them
    like those of a 202. The client looks at the state, sends `DELETE` for each message it
    saw waiting, and offers Stop again, with a **new** id.
- **Without a `stopId`** the second one is a stop of its own: it answers `nothing_running` (409), or 202 with an empty
  `withdrawn`, while the first one has the texts, and perhaps nobody got it. So after a 409 or an empty list, too, the
  client sends `DELETE` for each message it saw waiting. The answer is the whole text (it was taken back), or
  `already_running` (it was not).

### `POST /requests/{key}/answer`

`key` is the key of the request's entry (`req:…`). It can hold any character, percent-encoded.

```json
{"action": "accept", "content": {"colour": "Red"}, "question": "9f2c…"}
```

**`question`: the `fingerprint` of the entry the operator saw** when he answered. The server compares and stores in one step,
so an answer is never for a question that was put in its place meanwhile. A client of the chat core always sends it. Without
it the answer is taken, and its entry says `question_unchecked`.

`action`: `accept` (with the fields of the question's schema in `content`) · `decline` · `cancel` (skipped; at a plan
approval it stops the agent).

- **200** `{}`: taken. The card goes when the entry says so.
- **409** `conflict`: it is not open any more, somebody else was faster or its turn is over.
- **409** `question_changed`: another question or other choices stand there now, or the entry is gone (`question_gone`: its session has moved). The agent was not
  asked. The client shows the question as it is and lets the operator decide again; it never sends the old answer again
  by itself.
- **503** `not_stored`: nobody could compare, so nothing was sent.
- **422** `bad_answer`: `content` is missing with `accept`, or does not fit the question. It is still open.

**A permission** (an entry with `type: "permission"`) is answered the same way, with one of its `choices`:

```json
{"action": "accept", "content": {"choice": "allow_once"}, "question": "9f2c…"}
```

- `choice` is the `id` of a choice, exactly as the entry has it. `decline` means no; so does `cancel`.
- **`accept` needs `question`.** Without it: 409 `question_changed`. The fingerprint covers the title, the kind, the command or
  the path, and every choice. A "no" needs none.
- **An id is used once.** Asked again for the same call it is another request (`req:perm:<turn>:<call>:2`). A request that is closed in the
  entry is answered 409 `conflict` without asking the agent.
- **No answer is never a yes.** The request ends as `expired` when its turn ends, at a Stop, when nobody answers for ten minutes, when
  the agent or its chat service is gone; `reason` of the entry says which. A choice that was not offered is refused (422
  `bad_answer`) and the request stays open.
- A choice with **`lasts: true`** counts for more than this one time, whatever its name says. The client says so on its button, and for
  what: **`covers: {"tool": "bash", "until": "session"}`** allows every use of that tool in this session, not only this command.
- **What is allowed must have been readable, whole.** `title` can be shortened, also without a sign; `input` is what the agent wants to do. A
  client that finds no `input`, or a `cut` or `replaced` beside it, offers only the "no".
  `cut` also names `data.input` when MC itself left something of it out, because it lay too deep or was no real number, and when nothing stands in it (`{}`, only empty values).
- What this covers, and what the agent does without asking: `chat-over-acp.md`, "What `ask` covers".
- Only this route and today's route for questions answer it, both for an admin. That binds the agent as far as the agent's program
  can be trusted: in a sealed place the program belongs to the place, and what it may do outside is decided by the walls of that place.

### `POST /mode`

`{"mode": "plan"}`, one of `state.mode.options`.

- **200** `{}`; the switch follows `state.mode.value`, never this answer.
- **409** `agent_busy`: not while a turn runs or a question is open. **409** `unsupported`: this chat does not offer it.
  `default` is always taken: it is the way out of a plan mode that cannot be set again.

### `POST /effort`

`{"level": "high"}`, one of the levels of the thinking-level row in `state.options` (`category: "thought_level"`): the levels this chat's own
program offers, which differ by chat and by model.

- **200** `{}`; the switch follows `state.effort.confirmed`, never this answer. The program can take another level than the one asked for
  (omp clamps a level its model lacks, and sets `off` as `low`): a client shows what it confirms and says so when that differs from the choice.
- Taken **while an answer runs** too: it counts from the next answer on, the turn at work is not touched. A client says so beside the choice.
- **409** `unsupported`: this chat offers no such level, or none at all. **409** `agent_refused`: the program said no. **409** `chat_paused`.
  Nothing is written into the program's own settings: the level belongs to this chat.

### The context of a chat

There is no route. `state.context` holds `used` and `size` (tokens, each only when the program said it), `usedPct` (only with a `size`) and `at`
(when it was said). A client shows these and leaves out what is missing. A breakdown by part (`/context` of the program) is **not** read: asked
during a turn it ends that turn (measured on omp 18), and it writes into the chat.

### `POST /open`

No body. The chat's program does not start and is tried again after a pause (`state.notOpen.nextTry`): the next try comes now.

- **202** `{}`: taken. It is tried at once, but not sooner than 5 seconds after the last try began; `nextTry` says when. How it went says
  the state: `notOpen` is gone, or has its next time. However often and from however many devices it is pressed until then, it is one try.
  Pressed while a try is at work, one more follows if that one fails.
- It changes nothing else: not what waits, and not how often it is still tried by itself. The pause after it is the one that would have come.
- **409** `nothing_to_open`: no next try is waited for. The program runs, nothing waits, a Stop holds what waits, or it has given up; then a
  message starts it.
- **409** `unsupported`: an agent's image from before this. `capabilities.open` says beforehand whether the program knows it.

### `GET /commands`

No parameters. The slash commands of this chat's program, for the `/` menu of the field. Read-only: it sends
nothing to the program.

- **200** `{"commands": [{"name": "model", "description": "Set the AI model"}, …]}` — the name without the `/`;
  `description` is `null` when there is none. At most 300 rows; a name has at most 64 characters (`A–Z`, `a–z`,
  `0–9`, `_`, `-`, `:`), a description is cut after 200. No name comes twice (in any case), and rows without a
  usable name are left out. `new`, `clear` and `context` are left out too: MC's own commands are not offered as
  plain slash commands here.
- A program that reports no commands gives **200** with an empty list. It needs no folder: access and the other
  refusals are as for the routes here.

### The Files and Computer menu (a chat's own computer, ADR-121)

These four routes need a chat with a computer of its own. A chat that has none (an agent's chat) answers
**409** `no_computer`; the other access and refusal rules (`chat_gone`, `chat_record_disabled`) are as for the routes
here. Reading files needs a viewer and works in an archived chat and while the computer is off; the two switches need
an admin and refuse an archived chat (`chat_archived`).

### `POST /computer/off`

No body. **Turn off now**: stops this chat's computer at once, skipping the watching check and ending a running
install first; its files and the chat stay.

- **200** `{}`: off, or already off.
- **409** `turn_running`: a turn runs in this computer and its daemon answers; stop the turn first.
- **409** `install_running`: an install runs (only where it is not ended by this command).
- **409** `agent_busy`: another command of this chat holds the computer right now; try again.
- **409** `place_deferred`: Docker or MC cannot stop it now, or the disk guard defers it; try again.

### `POST /computer/github`

`{"on": true}` (the switch is off by default). Changing the switch renews the computer at once, so programs
installed in it go; the client says so first. The same value again changes nothing.

- **200** `{"on": <bool>}`: the switch now has this value.
- **409** `turn_running`: a turn runs in this computer; stop it first.
- **409** `install_running`: an install runs in this computer.
- **409** `agent_busy`: another command of this chat holds the computer right now; try again.
- **409** `place_deferred`: the disk guard or Docker defers the renewal; try again.

### `GET /computer/files`

No parameters. Every regular file of the chat's own files folder (`/workspace/files` in the computer), newest
first. Links are never followed and never listed.

- **200** `{"files": [{"path": "notes.txt", "size": 12, "modified": "2026-12-26T10:00:00+00:00"}, …],
  "truncated": false}` — `path` is relative to the files folder with `/`; `size` in bytes; `modified` in UTC.
  At most 500 files, looking at no more than 5000 entries and 12 folder levels; `truncated` is true when the walk
  stopped early or more than 500 files exist. A missing files folder is an empty list.
- Paths that are not UTF-8 or contain control characters are left out.

### `GET /computer/files/{path}`

One file of the chat's own files folder, read from the opened descriptor without following a link anywhere below
the folder. An image (`png`, `jpeg`, `gif`, `webp`) is shown inline; everything else, SVG and HTML above all, is a
download. The file name is sent in `Content-Disposition` with an ASCII fallback and `filename*` (UTF-8, RFC 5987),
so no character of a name can break the header.

- **200** the bytes, with `Cache-Control: private, no-store`, `X-Content-Type-Options: nosniff` and
  `Content-Security-Policy: default-src 'none'; sandbox`.
- **404** `file_unknown`: no such file, a folder, a link, a pipe or device, or a name that leaves the folder
  (`..`, an absolute path, an empty part). `path` is URL-decoded before it is checked.

## Every refusal

A test compares this table with the code (`backend/app/services/chat_place.py`, `REFUSALS`), in both directions.

| Status | `reason` | Where | The client offers |
|---|---|---|---|
| 401 | `signed_out` | in front | sign in; the message stays on the device |
| 403 | `not_allowed` | in front | try again |
| 429 | `too_many` | in front | try again |
| 404 | `chat_gone` | everywhere | the chat is gone for good; no further attempt |
| 404 | `chat_record_disabled` | everywhere | nothing: this installation keeps no record of its chats |
| 404 | `file_unknown` | computer files download | it is gone, or not a readable file: reload the list |
| 404 | `message_unknown` | ask, again | see there |
| 404 | `no_workspace` | files | nothing to mention: this chat has no readable folder |
| 409 | `chat_archived` | everywhere | take it out of the archive; the text stays in the field |
| 409 | `chat_paused` | send, again, effort | nothing to repeat: the text stays in the field. MC is set so that nobody would write down what is said here; an admin has to change that. `state.paused` and the list's `paused` say it before anybody sends |
| 409 | `unsupported` | everywhere | nothing: this chat's agent cannot do that; better not offer it (`capabilities`, `mode`, the levels in `options`) |
| 409 | `agent_refused` | everywhere | try again: the agent answered and said no, for a reason no other code has |
| 409 | `agent_busy` | mode, send | try again in a moment |
| 409 | `chats_busy` | send, again, mode; `limit` and `chats` are beside it | say how many chats of this agent can work at once and which ones do (`chats`: `[{"chatId", "title"}]`, can be empty), and try again when one is done. A chat at rest makes room by itself. A place is for a program: a chat in which a Stop holds messages and no program runs takes none, and can get this answer itself when somebody writes in it |
| 409 | `nothing_running` | cancel | nothing |
| 409 | `nothing_to_open` | open | nothing |
| 409 | `no_computer` | computer files, computer switch | nothing: this chat has no computer of its own |
| 409 | `turn_running` | computer off, computer GitHub switch | stop the turn first, then try again |
| 409 | `install_running` | computer off, computer GitHub switch | wait until the install is done |
| 409 | `turn_over` | cancel, with `turn` | nothing: what was to be stopped is over |
| 409 | `turn_not_alone` | cancel, with `turn` | say that the agent works on the next message now, and offer Stop again (without `turn`) |
| 409 | `conflict` | answer | "already answered" |
| 409 | `attachments_unsupported` | attachments, send, again: this chat's place has no folder MC can put a file in (a sealed place) | remove the files; the words can go alone |
| 409 | `attachment_not_delivered` | send, again: the file is there, but its copy cannot be made in the agent's folder (a full disk, something of the agent's at its name) | keep the files, change or try later |
| 409 | `place_off` | send, mode, effort: places are switched off, and this chat has one (`again` marks the message `lost` with `place_off` instead) | nothing is stored; read the chat, or continue in a new one |
| 409 | `place_waiting` | mode, effort; `working` is beside it | all places are working: try again when one is done (a message waits by itself instead) |
| 409 | `place_deferred` | mode, effort; also cancel, open and answer when the place was busy with another command for too long (the wait for it ends after 30 s, or when the client has gone) | MC or Docker cannot start the place now, or it is busy: try again in a moment |
| 409 | `place_failed` | mode, effort; `why` can be beside it | the chat's place does not start: say so; a message can be sent again |
| 409 | `earlier_unproven` | send, again: the chat's place keeps no message ids, and an earlier message still waits that may have reached it already | nothing is stored; take the earlier one back or dismiss it (`outcome_unknown`), then send again |
| 409 | `already_running` | take back | nothing: the agent has it |
| 409 | `too_early` | dismiss | nothing yet: the message can still arrive; offer it again after a minute |
| 409 | `outcome_unknown` | take back; `text` and `attachments` are beside it | offer the text for the field, and say that the agent may have it already |
| 409 | `question_changed` | answer | show the question as it is now, ask again |
| 409 | `question_gone` | answer | nobody has exchanged it, but it is not there any more: load the chat again, and keep what was typed |
| 409 | `message_id_conflict` | send: this id was used for other words | send it as a new message |
| 409 | `message_withdrawn` | send, again | send it as a new message |
| 409 | `queue_full` | send, again | try again |
| 413 | `too_large` | attachments | remove the file |
| 415 | `unsupported_file` | attachments | remove the file |
| 422 | `bad_request` | everywhere: not the shape described here | nothing: a mistake in the client |
| 422 | `bad_answer` | answer | correct the answer |
| 422 | `empty_file` | attachments | remove the file |
| 422 | `empty` | send: no text and no file | write something |
| 422 | `bad_text` | send: control characters | edit |
| 422 | `too_long` | send: over 20 000 characters | edit |
| 422 | `attachment_unknown` | send, again: no such file, or it has expired. `GET …/attachments/{id}` says it with **404** | add the file again; for the 404 the name without a picture |
| 422 | `install_blocked` | send: such a command does not go through the chat | edit |
| 422 | `session_command_blocked` | send: the same | edit |
| 503 | `agent_unreachable` | everywhere | like no answer: nobody knows whether it was done |
| 503 | `not_stored` | send, answer, cancel with a `stopId` | like no answer; nothing went to the agent |
| 503 | `stop_unknown` | cancel; `withdrawn` and `kept` can be beside it | look at the state, `DELETE` what waited, offer Stop with a new id |
