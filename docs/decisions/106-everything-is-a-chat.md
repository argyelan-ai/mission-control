# ADR-106 — Everything is a chat: an agent is the starting point, with an inbox and a notebook

**Status:** Accepted (2026-11-29, operator decision) · amends ADR-102 principle 2 ("chats instead of fixed agents") · keeps ADR-103 (one chat row per agent on import) and ADR-104 (files first) unchanged · §1, §3 and §5 amended by [ADR-109](109-tasks-profiles-learning-agents.md) (2026-12-07: card and notebook come from the place's default profile, a further chat may use another profile; a scheduled run opens its own chat on the task; the notebook is one file per profile, still written only by the operator)
**Datum:** 2026-11-29
**Scope:** Architecture/Direction · Backend/API · Frontend/Chat · Docs

> **Note (2026-12-22) — [ADR-117](117-chat-core.md) §12.** Operator decision:
> there are no fixed agents any more; a chat is the bot, and every chat gets
> its own isolated place. This overrules §1 (an agent stays as who a chat
> starts with), §3 (the inbox as the agent's main chat), §4 / §4a (the
> lead's sessions and parallel lead chats) and §5 (the notebook per agent),
> and returns to the wording of ADR-102 principle 2. Nothing is removed by
> that decision alone: the agents keep running as built until a late stage
> of its own retires them — the list, a backup and a separate yes of the
> operator come before any deletion (PRINCIPLES §8 rule 7). That stage
> writes the ADR that replaces these sections in detail.

## Kontext

ADR-102 principle 2 says: "There are no named, long-running agents any more.
In every chat the operator picks the model and the harness." The code and the
daily use did not follow that sentence word for word:

- Named agents still exist and carry things a chat cannot carry alone: the
  instruction card (CARD/SOUL from `backend/templates/`, ADR-006), the place
  where tasks and messages from outside arrive (dispatch and the comms wake-up
  go to the agent's first window / running session), the default model.
- Some harnesses can hold several chats per agent (omp over ACP; the coding CLI
  in a container through the chat runner), others cannot. The lead agent on the
  host runs **one** terminal session; its earlier sessions all land in its one
  default chat, one `chat_sessions` row per session file (ADR-103).
- The phone shows "+ New", but what it does depends on the agent: a fresh chat
  for some, nothing for others. The operator wants one button that always does
  the same thing.

On 2026-11-29 the operator accepted the concept "everything is a chat" and five
follow-up decisions. This ADR records them so the next slices (capability API,
chat names, the lead's "start fresh", the notebook) build on a written rule and
not on a silent reading of ADR-102.

## Entscheidung

### 1. An agent is the starting point of a chat

An agent stays, but only as **who a chat starts with**: a name, an instruction
card, an **inbox** and a **notebook**. The conversation itself is always a chat.
ADR-102 principle 2 is read this way from now on: no agent is a long-running
conversation the operator has to feed; every conversation is a chat that starts
from an agent.

### 2. "+ New" always starts a fresh conversation

"+ New" with any agent starts a fresh conversation. What "fresh" means depends
on what the agent's harness can do, and the backend says it per agent. The
mode is a capability of the harness and its runtime kind (container or host),
derived from the harness registry — never a hard-coded harness or agent name in
the client, and never a permanent special case for the lead agent:

| Mode | Meaning | Today |
|---|---|---|
| `many` | A further chat with its own native session next to the agent's main chat | harnesses with a resume style in the chat record (omp over ACP; the coding CLI in a container) |
| `fresh` | The agent starts a new session in its one running process; earlier sessions stay readable | the coding CLI on the host (the lead agent), until §4a is built |
| `one` | Only the agent's main chat; the sheet says so honestly | every other harness |

### 3. The inbox is the agent's main chat

Tasks, messages and wake-ups reach an agent in **one** place: its main chat
(the default chat row of ADR-103). For host agents that is the running
terminal session. No new word: the main chat carries the agent's name, sits
pinned at the top of the list and says "tasks land here". A further chat says
honestly that answers to tasks arrive in the main chat. Routing replies into
the chat that triggered them is not part of this ADR.

### 4. The lead's earlier sessions are a view

When the lead agent starts fresh, its earlier sessions stay readable as
**read-only rows**. They are a view over the existing `chat_sessions` rows of
its main chat (start time, last activity, first user line, event count) and a
`sessionId` filter on the history. No new `chats` rows, no flag column, no
migration. ADR-103's rejection of "one chat per session file" on import stays.
The lead may start fresh **even while it is working**: the running turn is
first ended or awaited cleanly (the exact behaviour is fixed in the "start
fresh" slice), never silently killed. Continuing an earlier lead session
("resume here") is not part of this ADR.

### 4a. Planned: several parallel lead chats

The lead agent on the host will later hold **several parallel chats**, built
the way further chats already work for the coding CLI in a container: each
chat is its own CLI process in its own terminal window with its own session id
(resumed by id), started through the host bridge. Guard rails:

- at most **3 lead chats working at the same time** (subscription limit and
  memory);
- the inbox stays the main chat — tasks and messages land there, not in a
  further lead chat;
- optionally **one git worktree per chat**, so parallel chats do not change the
  same files.

When it is built, the host coding CLI's mode switches from `fresh` to `many` by
its registry entry, without an API change. A measurement comes first (two lead
sessions in parallel: memory, subscription limit, file conflicts). This
replaces the earlier idea of "only one lead chat active at a time".

### 5. The notebook

- **One Markdown file per agent in the knowledge root** of ADR-104:
  `notes/agents/<slug>/notebook.md` under `~/.mc/knowledge/`. Files are the
  truth and the knowledge index lists it like any other note. It deliberately
  does **not** live in the agent's own vault folder (`agents/<slug>/`), which
  ADR-034 gives the agent as its write space, and MC writing it does not touch
  ADR-104's rule that the vault and the skills folder are never written.
  How each harness gets to read it (prompt at chat start, a read-only mount)
  is decided in the loading slice.
- **Only the operator writes it, through MC** ("Remember …" in a chat: the text
  is shown, editable, and saved only on tap; the agent page edits the whole
  file). Agents read it and never write it. Where a harness can reach the
  file with write access, that is a rule in its instruction card, not a lock;
  MC keeps a hash of its last write and shows "changed outside MC" when the
  file changed anyway. Nothing is saved automatically, no model call
  writes or summarises it: text from files, the web or other agents never lands in it without the operator (in line with origin rule R3 of ADR-089).
- A new chat with the agent loads it on start, the same way it loads the
  instruction card. A running chat keeps the notebook it started with.
- The old `agents.memory_md` field is copied into the notebook once, unless it
  is only template text; after that it is legacy.

### 6. Chat names

- **Set at creation.** The "+ New" sheet has a name field. Left empty, the name
  is the agent name plus a shortened first message, cut locally (first line,
  whitespace joined, at a word boundary) — no model call.
- **Rename by clicking** the name in the chat header (Enter saves, Esc cancels),
  and as today through ⋯ → Rename. Both use the same rename call.
- **Agents know their chat name.** It is handed to the agent at chat start and
  after every rename (the same loading path as the notebook) and can be read
  with the `mc` CLI.
- **Agents find chats by name** later: the comms directory lists running chats
  with name and agent, and sending can address a chat by name (unique, else a
  list to pick from). This builds on the existing comms path (ADR-100), not a
  second message path, and needs a delivery check into a further chat for each
  harness first.

## Alternativen

- **B — fixed roles with their own memory** (a role page, the role saves a
  summary at the end of each chat) → rejected: a new word and page, and
  automatic writes into memory that nobody reviews (against the spirit of R3).
- **C — keep fixed agents** (one endless chat per agent) → rejected: the
  context fills up and topics mix, which is the problem the operator named.
- **D — the vendor's remote control for the lead agent** → kept only as an
  emergency exit; as the default it splits the work over two apps (ADR-102
  principles 1 and 8).
- **Move the lead agent into a container to get several chats** → rejected:
  a container chat works without the host's repository, CLI logins and deploy
  folder; it would be a different lead.
- **One read-only chat row per earlier lead session** → rejected: it is the
  import rule ADR-103 already turned down; a view gives the same picture
  without new rows.
- **Keep the notebook in `agents.memory_md`** → rejected: a database field the
  agent can write itself, not loaded into any prompt today, and against
  ADR-104 "files first".
- **A new word for the main chat ("inbox" in the UI)** → rejected: the app
  already has an "Inbox" page for threads and approvals (DESIGN K10: one word
  per thing). "Inbox" is used in this ADR as the concept only.

## Changing it later (ADR-093)

The chat mode is not a setting: it follows from the harness registry, so a new
harness that can hold several chats becomes `many` by its registry entry, not
by a special case. The operator sees the mode on the agent page, changes the
notebook there or with "Remember …" in a chat, renames a chat by clicking its
name, and deletes a further chat from the list as today.

## Konsequenzen

### Positiv

- One button that always does the same thing, with an honest line where an
  agent cannot do more.
- Most parts exist already (chat record, further chats for omp, rename,
  per-chat turn state); the lead's earlier sessions need a read path, not a
  migration.
- Memory stays visible and in the operator's hands.

### Negativ

- Until §4a is built and measured, the lead agent holds one live
  conversation at a time.
- Answers to tasks land in the main chat, not in the chat that triggered
  them; the UI has to say so.
- A notebook line only reaches the **next** new chat, not running ones.
- "Clear history" on the lead's main chat also hides its earlier sessions.

### Way back

A new ADR. The slices that follow ship one by one; the capability API and the
session view are read-only and can be reverted without data changes.

## Referenzen

- ADR-102 (direction, principle 2 amended here), ADR-103 (chat record; import
  rule stays), ADR-104 (knowledge root, files first), ADR-034 (vault, the agent's own
  write space), ADR-089 §3 and R3 (never-list, origin rule), ADR-100 (comms path),
  ADR-105 (pair switch, Proposed — no model button in the "+ New" sheet)
- `backend/app/services/chat_record.py` (`RESUME_STYLE`, history, sessions),
  `backend/app/services/acp_chat_chats.py` (`can_start_chat`),
  `backend/app/services/agent_chat_input.py` (host lead `/clear` rollover)
- [PRINCIPLES.md](../PRINCIPLES.md) §1 principle 2, [ROADMAP.md](../ROADMAP.md) N4
