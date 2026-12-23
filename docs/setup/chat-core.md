# Chat core: the switches

The chat core (ADR-117) is a new way to keep the chats. It is built beside today's record and is **off
by default**. Three lines in `.env` switch it. `.env` is the only place.

| Line | Values | What it does |
|---|---|---|
| `CHAT_RECORD_ENABLED` | `false` · `true` | MC keeps a record of the chats (ADR-103). The core does nothing without it |
| `OMP_ACP_CHAT_JOURNAL` | `0` · `1` | the omp agents **write**: a journal of each chat, a file beside their session |
| `CHAT_CORE_MODE` | `off` · `shadow` · `on` | MC **reads** the journals: not at all, into a second database schema nobody sees, or into the real record |

## What the combinations mean

| Journal | Core | What happens |
|---|---|---|
| `0` | `off` | Today's chat. Nothing is written, nothing is read |
| `1` | `off` | Journals are only written. Nobody reads them. Good as the first step: nothing depends on it, and what is written now can be read later |
| `0` | `shadow` | **Nothing to read.** No error, and no result either |
| `1` | `shadow` | Both records are kept, the operator sees the old one. This is where they are compared |
| `0` | `on` | Nothing to read. Every chat stays with today's record |
| `1` | `on` | **Not yet.** The core writes the real record only for sessions that were handed over to it, and the hand-over is not built. Until then this does the same as reading nothing |

**Condition for `on`:** entries from the time of `shadow` stand in the shadow schema only. The hand-over has to take them
over into the real record **before** anybody reads it with `on`. Without that MC finds no entry for messages that
were answered long ago, and shows them as waiting. The hand-over needs a test for exactly this.

## Switch it on

The order matters: first the writers, then the reader.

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

One agent only: write `- OMP_ACP_CHAT_JOURNAL=1` into its service instead of the line with `${…}`. MC keeps it.

A sealed place has no `${…}` in its environment. MC writes the value itself there, when it writes the file.

## Switch it off

Set the line back and make the containers anew. First the reader, then the writers. Journals that are
there stay; they do no harm and can be deleted. The old record was written all the time.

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
