# Chat core: the switches

The chat core (ADR-117) is a new way to keep the chats. It is built beside today's record and is **off
by default**. Three lines in `.env` switch it. `.env` is the only place.

| Line | Values | What it does |
|---|---|---|
| `CHAT_RECORD_ENABLED` | `false` · `true` | MC keeps a record of the chats (ADR-103). The core does nothing without it |
| `OMP_ACP_CHAT_JOURNAL` | `0` · `1` | the omp agents **write**: a journal of each chat, a file beside their session |
| `CHAT_CORE_MODE` | `off` · `shadow` · `on` | MC **reads** the journals: not at all, into a second database schema nobody sees, or into the real record |

## How many chats stay open

`OMP_ACP_CHAT_MAX_OPEN` in `.env`: how many chats beside its own an omp agent keeps open at once. Empty means 6. A chat in which a Stop holds messages and no program runs does not count; one whose program still runs does, and it is not ended for another chat (too rare to be worth a further way of ending programs). Each open chat is a
process of its own; one more closes the idle chat that was used least recently, and when all of them work the new message is refused
with the names of those chats.

| One process of omp 18.14.2 | Memory of its own |
|---|---|
| opened, one short answer | 124 to 134 MB |
| after 20 turns with a tool, or in a long chat (1.2 MB of text) | 171 to 192 MB |
| after 30 seconds at rest, or with two helpers at work | 168 to 175 MB |
| for a moment while it starts, all together | 307 to 331 MB |
| while a command prints without end, all together | 500 to 1,000 MB |

Measured on 23 December 2026, three runs in a throwaway box of the agents' image (arm64, 2 processors) with a scripted model. About
76 MB of code come on top once. **Not measured:** MCP servers, a browser, a real model. So count about 200 MB for each open chat and
1.2 GB for six, and lower the number on a small machine.

## What the combinations mean

| Journal | Core | What happens |
|---|---|---|
| `0` | `off` | Today's chat. Nothing is written, nothing is read |
| `1` | `off` | Journals are only written. Nobody reads them. **Not for days:** what is said in this time has no record in MC, and shows as "from before" later |
| `0` | `shadow` | **Nothing to read.** No error, and no result either |
| `1` | `shadow` | Both records are kept, the operator sees the old one. This is where they are compared |
| `0` | `on` | Nothing to read. Every chat stays with today's record |
| `1` | `on` | **Chat by chat.** A chat that began in the core or was handed over is in the real record. Every other one goes on in the shadow, as with `shadow`. See "Move one chat" below |

## Switch it on

The order matters: first the writers, then the reader, **right after each other, while no agent works**. When the
reader starts, MC notes how long each journal is, with fingerprints. What stands in it up to there counts as "from
before". From then on MC writes down itself what the operator sends, and nothing else counts as his.

1. In `.env`: `CHAT_RECORD_ENABLED=true` and `OMP_ACP_CHAT_JOURNAL=1`.
2. **The omp agents' containers have to be made anew.** A restart keeps the old values. Their answer ends when
   you do it, so do it while none of them works.
3. Look whether it is there: `docker exec mc-agent-<slug> printenv OMP_ACP_CHAT_JOURNAL` says `1`. If it says
   nothing, the agent's service in `docker/docker-compose.agents.yml` does not have the line yet. MC adds it
   the next time it writes that file (when an agent is set up or switched). To have it now, add
   `- OMP_ACP_CHAT_JOURNAL=${OMP_ACP_CHAT_JOURNAL:-0}` to its `environment`. MC leaves it as it is.
4. After the next message a file `.mc/journal/<session>.jsonl` lies in the agent's session folder.
5. In `.env`: `CHAT_CORE_MODE=shadow`. Make `backend` and `mc-worker` anew
   (`docker compose up -d backend mc-worker`). The worker's log says `chat journal ingester started (mode=shadow)`.
6. **Look whether every journal was measured:** the end of `GET /api/v1/chat-record/core/compare?format=text` says since when MC
   keeps the words, how many journals it could read then, and names with `!` each one it could not. Or in the database:
   `SELECT since, key AS journal, value IS NOT NULL AND value <> 'null' AS measured FROM chat_words_kept, jsonb_each(journals)
   WHERE ended_at IS NULL;`. A journal that could not be read cannot be measured later: nobody knows any more what was
   written since. Nothing in it counts as "from before" then, so its older messages say "no record", for good. Switching off
   and on again does not help them: it only measures what is written while the core is off. So make the journal readable first,
   and then switch on.

**One agent only? Only half of it.** The journal can be on for one agent: write `- OMP_ACP_CHAT_JOURNAL=1` into its service
instead of the line with `${…}`; MC keeps it. Then only this agent's chats are read and compared. But `CHAT_CORE_MODE` has
no list of agents. With `shadow` MC writes down what is sent to **every** agent on the chat daemon, and every message to
them gets an id. What the operator sees stays the same, and if the database hangs, a message waits up to
3 seconds before it goes out and up to 3 seconds afterwards, so about 6 seconds in all.

A sealed place has no `${…}` in its environment. MC writes the value itself there, when it writes the file.

## Switch it off

Set the line back and make the containers anew. First the reader, then the writers. A worker that still runs with the old
value does no harm: it reads nothing once the backend has stopped keeping the words. Journals that are
there stay; they do no harm and can be deleted. The old record was written all the time.

MC remembers every time in which it kept the words (`chat_words_kept`, one row each; never delete one). Switched on again,
only what was written while it was off counts as "from before" in addition. What had no record in a time before has none
for good. The comparison names each journal that could not be read when the core was switched on, and each one that could not
be read when it was switched off.

## What deleting a chat reaches

A deleted chat goes for good 30 days later, and so does what was before a clear. In the database nothing of it is left then:
its entries, title, state and waiting messages, in the record **and in the shadow**, and the messages, answers and stops
that MC kept itself, with the files that were sent with them. This does not depend on the switches of the chat core, and it
does not wait for the worker. The daily run that does it needs `CHAT_RECORD_ENABLED=true`: switched off, it deletes nothing.

After a clear the chat itself stays, and with it the name a person gave it. A title that the agent's program made goes with
the words it was made of, unless it came after the clear. A clear leaves stops alone; they go after a day anyway.

It does **not** reach what others keep:

| Where | What stays |
|---|---|
| the agent's session folder (omp: `~/.mc/agents/<slug>/omp-sessions/`; Claude Code: `…/claude-config/projects/`, a further chat `…/claude-config/chats/<chat id>/`) | the harness's own file, today's copy (`.mc/<…>.jsonl`), the journal (`.mc/journal/`), a recording (`.mc/wire/`), the daemon's state file with the beginnings of waiting messages. The agent's memory is made of the first of them, so MC never touches this folder |
| `~/.mc/sealed-chats/<slug>/` | MC's copy of a sealed place's session folder |
| `~/.mc/chat-media/<agent>/` | pictures that tools returned. The oldest go when the folder is full, all with the agent |
| `~/.mc/references/` | files that were sent in today's view: MC has no list which message they belonged to |
| approvals, tasks, activity | what was made out of a chat has a life of its own |
| backups | the database as it was on that day |
## Try it on a live system: new chats in the core

With `on` a new chat can **begin** in the core (`"core": true` when it is created). Every other chat stays as it is.

1. Have a backup of the database, and `shadow` running with clean nights (`python -m app.services.chat_compare --days 7`).
2. The omp agents' image has to be the one of this version, and `OMP_ACP_CHAT_JOURNAL=1` (see "Switch it on", 1 to 4).
3. In `.env`: `CHAT_CORE_MODE=on`. Make `backend` and `mc-worker` anew, both. The worker's log says `mode=on`.
4. Nothing to switch per person: with `on`, "New chat" begins a chat of the core, and the chat list shows only the core's chats. What was before
   (an agent's one endless chat, groups, head runs) is under More › "Older chats" and works as it did. The stored setting `chat.view` is no longer read.
5. Begin a chat with "New chat" (only agents whose program writes a journal are offered). `409 no_journal` means that this agent's program writes none: go back to 2. No chat was made.
6. Look at: the answer comes in while it is written; `SELECT title, core_since FROM chats WHERE core_since IS NOT NULL;` names the
   core's chats; the nightly comparison goes on for all others and says how many live in the new record alone.
7. **The way back, for one chat:** `handover back <chat id>` (below). It is then a chat of today's view, whole.
8. **For all, in this order:** first `handover back all`, then `CHAT_CORE_MODE=shadow`, then `backend` and `mc-worker` anew.
   The other way round loses nothing either, but these chats stand still (`paused`) until it is `on` again or they are moved back.
9. **To an older version of MC: `handover back all` first, before anything else.** An older one knows nothing of paused chats: today's
   view would show such a chat as far as it was written, take new messages, and with the core not `on` never show their answers.
10. A later conversation of such a chat with a program that writes no journal is kept by today's writers, in the same chat.

## Move one chat

`CHAT_CORE_MODE=on` moves nothing by itself. Each chat moves alone, and today only by hand:

```
docker compose exec -u mcuser backend python -m app.services.chat_core.handover there <chat id>
docker compose exec -u mcuser backend python -m app.services.chat_core.handover back <chat id>
```

**No move deletes anything.** What goes out of sight is set aside for 30 days. A move itself stays as long as the chat is moved: it says what today's copy looked like then, so `back` still sees a copy written anew after the month. Each move says its numbers: before, taken over, set
aside, after. The number that should have come is counted where it comes from; if it is not there afterwards, nothing happens.
Clearing or deleting a chat reaches what is set aside too. A very long chat can take a minute. The command says every few seconds what it
is doing, and the chat can be used meanwhile.

**There** reads the journals to their end and compares all sessions of the chat. Then the compared entries go into the real
record in one step, and what today's writers have of the same part is set aside. What was there before the journal began stays, and
so does what MC itself wrote, and an entry that only the database has. Earlier task lists and answers to
questions that only the database has are named and set aside; `back` shows them again, for 30 days. If something came since the comparison, it compares that too
and tries again.

**When it refuses, nothing was changed, and it says what helps.** If there are two reasons for `--all-the-same`, one refusal names
both. When `--all-the-same` would help, the refusal also says in one sentence what it would do now: how many of the
entries the chat holds (also those a clear hides) are set aside, how many come in their place, and that `restore` shows them again (the move is made and
undone to count it). There is always a way:

| Reason | What it means | What helps |
|---|---|---|
| `agent_busy` | a turn, a helper or an open question | wait until the turn has ended, answer the question, or Stop |
| `message_waits` | a message waits to be sent, also one that a Stop held. One the agent did not get (lost) holds nothing | take it back, or wait until it is answered |
| `went_on` | something came in while it moved (`there` tries eight times first) | again, when the chat rests |
| `compare_not_clean` | the two records differ; it names every message that would go out of sight | `--all-the-same`: today's entries are set aside, `restore` shows them |
| `session_not_known` | of an older session nobody can say what the core has (its journal is gone or damaged) | `--all-the-same`: these sessions stay in the chat as they are |
| `turn_open` | an answer of the agent began and has no end: it still works, or its program stopped or crashed in the middle | wait for the end, or Stop. After a crash the program's next start closes the answer (`interrupted`): start the agent again, or send it a message |
| `current_session_not_known` | the same, and the chat goes on with that session | `/new` in the chat and a message. If that began a new conversation in this chat: `--all-the-same`. If it opened another chat (the new view, or `CHAT_RECORD_NEW_AS_CHAT`): go on in that one, it can move; this one stays with today's writers and works as before |
| `nothing_to_move` | the core has nothing of the chat yet | a message, then again |
| `compare_running` | another comparison | again, in a few minutes |
| `chat_archived`, `core_is_not_on` | | unarchive it; `CHAT_CORE_MODE=on` |
| `chat_deleted` | the chat is deleted | nothing: it need not move. To keep it, restore it first (Undo, or `POST /api/v1/chat-record/chats/<id>/restore`) |
| `no_agent` | the chat did not begin with an agent, so the core has nothing of it | nothing: it works as before |
| `chat_gone` | no such chat, or its record was purged | check the id |
| `old_copy_incomplete` (`back`) | today's copy misses something; it names what | `--all-the-same`: what is missing is set aside |
| `copy_ids_changed` (`back`) | today's copy is not the one the chat moved with: written anew, shorter, or the agent's own file stands for it, so its entries have other ids | `--all-the-same`: the chat shows today's copy as it is, everything else of the session is set aside |
| `move_unknown` (`restore`) | no move with that id | `aside <chat id>` lists the moves with their ids |
| `numbers_do_not_add_up` | a fault in MC; the chat is as it was | report it with the numbers |

**A moved chat is shown by the new view only.** So move test chats only, until that view is there.

**Back** works at any time, also while the agent works, for a deleted chat, and when the core is switched off or the new view is
broken. Today's copy was written all the time, but it can have holes: a full disk, or a file somebody changed. So it is compared
first. If it misses something, `back` does nothing (`old_copy_incomplete`) and names what. A session without any copy, or a chat
whose agent is gone, keeps its entries as they are.

**Who is who is told by the keys alone, never by the words.** A move notes how long today's copy was and which keys it had then.
If the copy no longer begins with these keys (it was written anew, cut short, or it is lost and the agent's own file is read in its
place), nobody can tell which of its entries the chat showed already: `back` does nothing (`copy_ids_changed`) and says why. With
`--all-the-same` it always goes through: the chat shows today's copy as it is, and everything else of the session is set aside
(`anew` counts the sessions); `restore` shows it again. Today's import goes on after the end of that copy, so nothing comes twice.
With the same keys, a row that only the database had, and that a move set aside, comes back by its key.

It also counts, each by itself, what is not shown any more because today's chat never shows it: answers the agent began by itself,
answers a restart cut off, and entries of a turn that is not over; these last it names one by one. The chat can move again later, also after a `restore`.

**What was set aside:**

```
docker compose exec -u mcuser backend python -m app.services.chat_core.handover aside <chat id>      # every move, its numbers, its id
docker compose exec -u mcuser backend python -m app.services.chat_core.handover restore <move id>    # shows again what the chat does not have
```

`restore` looks for the words, because the two writers give their entries other keys. With `--all-the-same` it brings everything back,
also what is there already.

**An older version of MC** cannot be put in place while a chat is moved: `alembic downgrade` refuses, because nobody would write the
chat any more. Move every chat back first; deleted ones do not count. It also refuses while something is set aside; `alembic -x drop_set_aside=yes downgrade …`
drops it. Run an older image only after that downgrade: on the newer database it would purge a deleted chat and leave what is
set aside of it.

**Before you set `CHAT_CORE_MODE` from `on` to anything else, move every chat back.** A moved chat has no other writer: it stands
still while the core is not `on`, and goes on when it is again. `SELECT id, title FROM chats WHERE core_since IS NOT NULL;`
names them.

If it happened all the same, nobody can overlook it: the backend's log says `CHATS ARE PAUSED` at the start, the comparison
names them, and the chat itself says so in the app. Nothing can be sent there (`chat_paused`), so nothing is left lying. Then
either switch the core `on` again, or move them back from there. The command needs neither the core nor the worker:

```
docker compose exec -u mcuser backend python -m app.services.chat_core.handover back all
```

It names every chat it could not move and goes on with the others. Afterwards restart nothing: today's record goes on by itself.


## Record one test chat in full

For looking closely at one chat, the agent can record every message between MC's daemon and the harness. It
holds everything that was said. **Use a test chat only**, and delete the recording afterwards.

It needs the journal to be on, and is switched by an empty file, `record-wire`:

- the agent's main chat: in its session folder,
  `docker exec mc-agent-<slug> sh -c 'touch ~/.omp/profiles/mc-agent/agent/sessions/<folder>/record-wire'`
- a further chat: `…/<folder>/.mc/chats/<chat id>/record-wire`

It is read when the chat's process starts, so restart the agent, or open the further chat for the first time
after that. The recordings are in `…/<folder>/.mc/wire/`, at most 64 MiB each and 256 MiB together, readable by the
agent's user only. Delete `record-wire` and restart to stop.
