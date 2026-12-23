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
| `1` | `on` | **Chat by chat.** A chat that was handed over is in the real record. Every other one goes on in the shadow, as with `shadow`. The hand-over is not built yet, so today `on` does the same as `shadow` |

**Condition for `on`:** entries from the time of `shadow` stand in the shadow schema only. The hand-over has to take them
over into the real record **before** anybody reads it with `on`. Without that MC finds no entry for messages that
were answered long ago, and shows them as waiting. The hand-over needs a test for exactly this.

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
