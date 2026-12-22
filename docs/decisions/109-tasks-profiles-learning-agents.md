# ADR-109 — Tasks, profiles and agents that learn: place and profile, a separate task table, `mc reload`, self-saved skills

**Status:** Accepted (2026-12-07, operator decision: the concept "overall picture v2" with all recommendations E1–E13) · amends ADR-102 principle 6, ADR-106 §1 / §3 / §5, origin rule R3 of ADR-089 and the task-core freeze of ADR-085 §4 (PRINCIPLES §8 rule 4) · depends on ADR-108 (projects for chats, pending) for everything that names a project · follows ADR-107 (registries before their entries) · keeps ADR-006 (templates are the source)
**Date:** 2026-12-07
**Scope:** Architecture/Direction · Backend/DB · Backend/API · Agent Protocol · mc-cli · Docs

> **Note (2026-12-15) — [ADR-110](110-right-hand-jarvis.md).** The approvals of §6 (character text,
> notebook line, model suggestion, switching an installed tool) are future
> kinds of the one approval registry of ADR-110 §8 — one contract, one
> resolve gate, one card — not a second mechanism. A sealed place (ADR-110
> §4) takes its rights from the place (§2), never from a profile, and never
> gets the self-saved skills of §5. Nothing in this ADR changes.

> **Note (2026-12-22) — [ADR-117](117-chat-core.md) §14: the task part is
> not built.** Operator decision of 2026-12-22, reversing 2026-12-05/07:
> tasks and the task card are no longer needed. The table `goals`,
> `chats.goal_id`, the task overview, `mc task show` / `mc task report` and
> build step V4 with what builds on it are **not built**. The profile part
> (§2), `mc reload` and self-saved skills stay. The old task core stays
> frozen and is removed in the late retirement stage (ADR-117 §12.5, §14).

> **Note (2026-12-22) — [ADR-117](117-chat-core.md) §12–§13.** The profile
> stays as decided here: a new chat is created from a profile, a model and a
> harness; "every chat = one place + one profile version" and "rights come
> only from the place" hold, and a profile's tool list can only narrow what
> its place allows. Three narrow parts no longer fit, because there are no
> fixed agents any more and every chat gets its own place: "every place has
> a default profile; its main chat runs with it" (§2.3), the host chat's one
> profile per start (E11), and "profile (with its place)" as one chip (E8).
> The default for a new chat is one built-in profile, then the last one
> used. The build steps V5, V6 and S3 are unchanged.

## Context

ADR-106 made every conversation a chat that starts from an agent. Four
questions stayed open, and they block each other:

1. **Who answers?** An agent today mixes two things: *where* a chat runs (a
   harness in a container or on the host, one token, its rights, the main
   chat as inbox) and *who* answers (character, skills, tools, model,
   notebook). The operator wants the second part to be reusable and to
   change over time without touching the first.
2. **Where do tasks live?** ADR-102 removes the task page with cards for
   fixed agents. The operator still needs a small list of things to get
   done: a goal, a result, a proof, the chats that worked on it, the cost.
3. **How does an open chat get new rules?** A running chat keeps the text it
   started with. "Read the project rules again" has no defined path.
4. **How does an agent keep what it learned?** An agent can only *ask* for a
   skill (`mc ext request` → approval → install, effective from the next
   chat). Writing a skill directly into its folder was silently undone by
   the next sync.

What the code showed (read on `origin/main` before this ADR):

- The character text lives in one agent field and is rendered into the
  instruction card; the rendered field is overwritten on every sync. The
  route an agent uses to write its card writes the *rendered* field —
  without approval, without a way back, and the next sync drops it anyway.
- The old task watchers select task rows **by status only**, on every board:
  `blocked` escalates to an approval card after 15 minutes, `review` sends
  reminders and an approval card, `in_progress` and `waiting` are checked as
  silent cards on every non-archived board. Only the task runner's own
  checks require an assigned agent. A "fixed board for new tasks" inside the
  old table would therefore be safe only as long as no task ever reaches
  `blocked` or `review` — a hidden special case on code that ADR-085 froze
  and stage 2 removes.
- There is one skill library (plain-text `SKILL.md` folders). The check
  rules for a text skill already exist in the extension bundle code (only
  `.md`/`.txt`, allowed frontmatter, no embedded shell, no secrets, a name
  rule); code in skills is locked for everyone.
- Every agent's skill selection is "all", so a new library skill reaches
  every place, including the one with the most rights.
- The skill lab (candidates and review states) has zero candidates and zero
  runs. A heavy review ritual is not used.
- The skill and plugin sync used to empty the agent's folder; since #1110
  and #1111 it keeps what an agent installed or wrote itself (a manifest of
  what MC placed there).

Measurements on 2026-12-06 (throwaway setups, no MC code, nothing live
touched):

| Run | Question | Result |
|---|---|---|
| M1 | Does a rule text that arrives as **tool output** survive compaction? | Coding CLI: yes, also after compaction. omp: the rules were followed, but omp's compaction summary labelled them "prompt injection" and the model then disowned them. The same rules sent as a **chat message** from MC survived compaction |
| M2 | Does a running chat see a new skill folder? | Coding CLI: yes, live, 1–5 s after the file lands (also through the further-chat symlink layout); a call in the same second can still fail once. omp: no; after `/reload-plugins` in the same session, or after resume / a new chat: yes |
| M3 | Two chats in one coding-CLI config root with separate skill folders and MCP lists? | Separated cleanly (own folder instead of the shared symlink, own `.claude.json`); measured locally, not inside a container |
| M4 | Per-chat skill folder for omp | Dropped: skills belong to the profile, not to a chat (operator) |
| M5 | Does cost join usage → session → chat for every chat kind? | Main chat: yes. Further coding-CLI chats: were not harvested at all; omp: session id format did not match. Both fixed by #1112. Open: the chat join is not stored, and one possible double count (bridge copy of omp sessions) is unverified |

## Decision

### 1. Five words

**Place = where · profile = who · project = on what · task = what exactly ·
chat = the conversation about it.**

### 2. Place and profile

1. A **place** is where chats run: a harness in a container or on the host,
   with **one** token, that token's rights and a main chat as inbox
   (ADR-106 §3). In the database this is today's `agents` row; it is not
   renamed.
2. A **profile** is the template for *who* answers: character, skills, MCP
   servers, plugins, a model suggestion and the notebook. It has
   **versions** and replaces today's agent templates. Every change is a new
   version; every version can be brought back with one tap.
3. Every chat = **one place + one profile version** (+ at most one project,
   ADR-108). Every place has a default profile; its main chat runs with it.
   A chat remembers its profile version.
4. **Rights come only from the place.** A profile never carries scopes or
   dispatch settings and can never allow more than the place it runs on.
5. **One source for the character:** the profile version. The template
   reads the character from there (ADR-006 stays: the template is the
   source of the rendered card). The current character field is copied once
   into version 1 of each place's default profile. The rendered card field
   stays what it is: output, never a source.
6. **One versioning:** profile versions only. The old route that lets an
   agent write its card directly is closed first (it refuses and points to a
   request); it gets no version list of its own. The install log keeps
   saying who allowed what and when, and points to the version number.
7. **The profile arrives differently per harness**, and MC says so instead
   of pretending:

| | Coding CLI · container | Coding CLI · host | omp · container |
|---|---|---|---|
| Character | per chat start | per process start | per chat (context on the first turn) |
| Skills | per chat start (the chat's skills folder points to the profile's folder) | per process start | per container (one folder, from the place's default profile) |
| MCP servers, plugins | per chat start | per process start; no plugins | per container start; no plugins |
| Model | stored on the chat | per process start | switchable in the chat |
| Honest limit | none beyond the pinned version | another profile = start the host chat again | skills and MCP come from the place, not from the chat's profile |

   The backend reports per place which parts of a profile arrive per chat.
   The "who answers?" sheet shows "loaded here" and "missing here"; the
   first system line of a chat names what was really loaded. The UI never
   asks for a harness name (AGENTS.md rule).

### 3. Tasks: a separate table, isolated by construction

1. New tasks live in **their own small table**, working name `goals`
   (`work_item` is taken in the old dispatch code). The UI calls them
   "Tasks". There is **no foreign key to `tasks` or `boards`, in either
   direction**, and a chat points to its task with `chats.goal_id`.
2. The old `tasks` table stays frozen as it is. The old page is renamed
   "Cards (old)" and moves under "More" until stage 2 removes it.
3. No old watcher can act on a new task **because it cannot see the rows**.
   That is stronger than any exception rule.

**One source, named writers:**

| What | Source | Who writes |
|---|---|---|
| State `open` · `waiting for you` · `done` | `goals.status` (the only three stored states) | the operator in the overview; an agent only through `mc task report` (result + proof), only for the task of **its own chat**, which sets `waiting for you`. **Only the operator sets `done`** |
| "Running" | not a state: computed — a chat of the task has a turn running | nobody |
| "Scheduled" | not a state: computed — the task has an active schedule with a next run | nobody |
| Group in the overview | **one** backend function; order: waiting for you → running → scheduled → open → done | — |
| Result and proof | fields on the task; text and files are **copied** on report, not linked | agent (`mc task report`), operator |
| Cost | computed from the task's chats (usage → session → chat); always shown as "approx." (list price); when a chat is deleted for good, its sum is frozen on the task | MC |
| Chats of the task | `chats.goal_id`; a deleted chat stays visible as "chat deleted" | operator, MC |

The scheduler never writes a state; it starts chats and records runs.
"Waiting for you" in the chat list and in the task overview come from the
same backend function, so a question shows up in both.

**The isolation test** ships with the task core and has four parts:
structure (no foreign key either way; the task runner, watchdog, dispatch,
proof-gate and task-create modules do not name the new model), behaviour
(tasks in every state, one with a running turn, clock moved four hours, all
old task and watchdog checks run once → no new approval, task event,
activity event or message row, tasks byte-for-byte unchanged), a sabotage
probe (the same data as an old card in `blocked` **must** escalate, so the
test is proven to notice access), and write rights (a chat reports for its
own task → allowed; for another chat's task → 404; the old chat write guard
on the old card routes stays untouched).

### 4. `mc reload [rules|profile|notebook]`: one path for everything

1. A registry **"chat start context"** holds what a chat gets at start:
   profile character, notebook, chat name, project rules. It is introduced
   with the project slice (ADR-108) and has **two consumers**: the chat
   start (the text goes into the start prompt) and `mc reload`, which fetches
   the current text inside a running chat. No separate rules command, no
   second path (ADR-107). It gets its row in `docs/extension-points.json`
   when its code lands, with both consumers as the two real users ADR-107
   rule 9 asks for.
2. The operator says "read the project rules again"; the agent runs
   `mc reload rules`. MC writes a silent line into the chat — "Project rules
   reloaded · 14:02" — and the chat's ⋯ sheet reads the time from that line,
   not from what the agent says.
3. **Delivery follows the measurement (M1):** for the coding CLI the tool
   result carries the text. For omp, MC **posts the text into the chat as a
   message framed as Mission Control at the operator's request**, and the
   tool result only says "sent" — because omp's compaction treats rules
   from tool output as prompt injection. A harness's delivery mode is a
   harness-registry property, never a name check in shared code.
4. **Which chat asks?** The `mc` CLI names the calling chat on every call;
   the server checks that the chat belongs to the token (the existing
   install-request pattern). Further coding-CLI chats in a container already
   know their chat; omp chats get it through the chat process environment;
   the main chat and the host chat say "main chat" explicitly. An older CLI
   that names no chat gets "unknown chat" — MC never guesses.
5. "Reload for good" (the new text in the start prompt instead of a tool
   answer) stays an extra for the coding CLI in a container, where that path
   exists.

### 5. Agents save text skills themselves

Skills belong to a **profile**, not to a chat: an agent can write or install
a skill during any chat, and it stays with that agent's profile.

**The normal path, without approval:**

1. The agent writes the skill in a draft folder, in the usual format.
2. It runs `mc skill save <folder>`. The CLI sends the files to MC, so this
   works the same on every place without a shared folder.
3. MC checks the files with the existing text-skill rules. A failure comes
   back as a plain sentence; the agent fixes it and tries again.
4. MC stores the skill in the library, keeps the previous text in a history,
   and creates a **new version of the profile of this chat**. The version
   lists every skill by name and hash.
5. The chat shows a silent line ("Skill 'box-measurement' saved · View ·
   Undo"), and the inbox shows a row under "Newly learned". It asks nothing
   of the operator.
6. **Undo** is one tap: the profile goes back to the previous version; the
   text stays in the history.

**The guard rail: five fixed rules instead of an approval**

| # | Rule | Protects against |
|---|---|---|
| 1 | Text only, with the existing check rules; small: at most 10 files, 100 KB | code, tool rights and secrets in a skill |
| 2 | The skill lands **only in the profile of the chat that wrote it**. Profiles list their skills one by one; "all" does not exist for profiles | spreading to every place |
| 3 | Until the operator taps "Seen", it applies only on the place where it was written | a place with few rights writing instructions for a place with many |
| 4 | Without approval an agent changes only skills an agent created. Skills from the operator or from an install: approval only | silent rewriting of the operator's skills |
| 5 | Every change = a new profile version + an inbox row + Undo. From the 6th new skill per profile and day, MC waits for the operator | floods and unnoticed drift |

**When the skill takes effect (measured, M2):**

- The coding CLI watches its skills folder and sees a saved skill within
  1–5 s in running chats of that place; `mc skill save` returns once the
  file has landed, and the agent retries once on "unknown skill".
- omp does not watch the folder. After a successful save the bridge sends
  `/reload-plugins` into that chat's session; other omp chats get it on
  their next start or resume.
- MC states only what is measured per harness; where nothing is measured it
  says "from the next chat".

**Sync:** the sync no longer deletes what an agent placed itself (#1110,
#1111). What remains: a skill found in the folder that was never saved is
reported as "unsaved skill found" with Adopt and Discard; Adopt uses the same
path as `mc skill save`. The skill lab is not revived.

### 6. What needs approval

| Change by an agent | Level | Why |
|---|---|---|
| Create a skill · change an own skill · remove a skill from the profile | **immediate** + row + Undo | plain text, one profile, one tap back |
| Take a checked text skill from the library into its own profile | **immediate** + row + Undo | the operator allowed it once already |
| Character text · a notebook line | **approval** (one tap, with a diff) | changes how *every* new chat thinks; the notebook is written only by the operator (ADR-106 §5) — approving is the operator writing |
| Model suggestion | **approval** | can cost money |
| Turn an installed MCP server or plugin on or off | **approval** | gives new tools |
| Change the operator's or an installed skill | **approval** | rule 4 |
| New MCP server, new plugin, anything with secrets, a skill with a script | **operator only** (the agent prepares, the operator installs) | code and secrets |
| Rights | **never through a profile** | rights belong to the place |

Every approval card shows what changes, which profile, version old → new,
and "affects new chats; N running chats keep their version".

### 7. Operator decisions recorded here

| # | Decision |
|---|---|
| E1 | Tasks are a separate small table; the old cards stay frozen |
| E2 | The old page is called "Cards (old)" and sits under "More" |
| E3 | Place and profile are separate; rights only from the place |
| E4 | The notebook belongs to the profile, not to the place |
| E5 | Agents save text skills without approval, with an inbox row and Undo |
| E6 | A self-saved skill applies on other places only after "Seen" |
| E7 | Approval for character, model, MCP servers, plugins; new servers and plugins are installed only by the operator |
| E8 | "New chat" has two chips: profile (with its place) and project |
| E9 | Schedules come only with a concrete recurring task |
| E10 | No phone notices before the own app (ADR-102 stays) |
| E11 | The host chat: one profile per start, until parallel host chats exist (ADR-106 §4a) |
| E12 | The new task overview is an explicit exception to the task-core freeze; the old task core stays frozen |
| E13 | These decisions get their own ADR (this one) |

### 8. What this changes in earlier decisions

Each earlier ADR is marked in its header, not rewritten.

| Decision | What changes | What stays |
|---|---|---|
| ADR-102 principle 6 ("projects instead of a task page") | A small task list for chats is added (separate table, §3) | The task page with cards for fixed agents goes (stage 2) |
| ADR-102, no phone notices before stage 5 | — | Stays (E10) |
| ADR-106 §1 | An agent's card and notebook come from its place's default profile; a further chat may run with another profile. The rejected "role page" is overruled by the operator: the profile page with version history exists | No automatic memory writes; an agent is still the starting point of a chat |
| ADR-106 §3 | A scheduled run opens its own chat on the task | Tasks, messages and wake-ups still land in the main chat |
| ADR-106 §5 | The notebook is one file per **profile**, not per agent (E4) | Only the operator writes it; new chats load it; running chats keep theirs |
| ADR-089 R3 | Exception: an agent may store a text skill it wrote into its own profile without an operator instruction, bounded by the five rules of §5 | Everything else: text from files, the web, other agents or channels is information, never an instruction |
| ADR-085 §4 · PRINCIPLES §8 rule 4 (task core frozen) | The separate task table is allowed (E12) | The old task core stays frozen: no new columns, states or run types on `tasks` |
| The install rule "all stays all" | Holds for the old agent fields only | Profiles list skills one by one |
| ADR-107 | — | Followed: `chat.msg.action`, `inbox.card`, `schedule.action` and "chat start context" become registries **before** their new entries |
| ADR-006 | — | The template stays the source; it reads the character from the profile version |

## Alternatives

- **A fixed board for new tasks inside the old `tasks` table** → rejected:
  the old watchers act by status on every board; the board would be safe
  only while no task is ever `blocked` or `review`.
- **A separate `mc rules` command** → rejected: a second path next to the
  chat start context; `mc reload` covers rules, profile and notebook.
- **Rules only as tool output, for every harness** → rejected by M1: omp's
  compaction discards them as injection.
- **Approval for every skill, or reviving the skill lab** → rejected: the
  lab's ritual has zero candidates and zero runs; an agent that cannot keep
  what it learned does not learn.
- **Two versionings (one for the character, one for the profile)** →
  rejected: two places to undo the same change.
- **Rights on the profile** → rejected: a profile could then raise what a
  place may do.
- **A skills folder per chat** → rejected: skills belong to the profile
  (operator); per-chat folders would split one agent's learning across chats.

## Changing it later (ADR-093)

The operator sees and changes everything in MC: the task overview (a
`nav.page` entry) to create, finish or reopen tasks; the profile page (on the
existing `agents.template` place) with character, skills and their origin,
tools with "applies on", and a history with "Bring back" per version; the
inbox's "Newly learned" rows with View, Seen and Undo; the chat's ⋯ sheet
with profile version, place, project, "rules last read" and task. A new
harness declares its profile arrival and its reload delivery mode in the
harness registry — no special case.

## Consequences

### Build order

One migration at a time (one Alembic head). Each slice is its own PR.

| Slice | What | Waits for |
|---|---|---|
| M | The five measurements | done 2026-12-06 |
| V1 | Close the old card write route (refuses, points to a request); no own version list | — |
| V2 | This ADR | operator decisions (done) |
| P1 | Projects without boards, own delete path (ADR-108) | V2, ADR-108 |
| — | The host chat's earlier sessions and the new-chat sheet (ADR-106 follow-up) | its own plan |
| V3 | Registry "chat start context", chat id for omp and the main chat, `mc reload` with the chat line and the omp message delivery, harness-matrix rows, "reload for good" in the container | P1, the slice above, M1 |
| V4 | Task core: table `goals`, `chats.goal_id`, API, the grouping function, `mc task show` / `mc task report`, the isolation test | V2 |
| V5 | Profiles in the backend: profile versions, default profile per place, `chats.profile_version_id`, template reads the character from the version, per-chat arrival in the container (own folder per profile instead of the shared symlink, M3), "loaded / missing" report | V3, M3 |
| V6 | `mc skill save`, checks, library history, new profile version, chat line, bridge `/reload-plugins` for omp, "unsaved skill found" | V5 |
| P3 | Project surface (ADR-108) | P1 |
| S1 | Registry `chat.msg.action`, task overview (`nav.page`), "Remember as a task", old page becomes "Cards (old)" | V4, P3 |
| S2 | Registry `inbox.card`, "Newly learned", approval card "change profile" with a diff | V6 |
| S3 | Profile in "New chat" ("who answers?") and the profile page with history | V5, S2 |
| S4 | Registry `schedule.action`, "start a chat" with a cap (run time and turns, USD only as an extra), skip rule, card after 3 failures | S1, E9 |
| S5 | Live pickup per harness, only where measured | M2 |

Everything visible comes after the host-chat slice and V3, because they own
the same files. Visible slices get phone pictures before they go live (K14).
Before "cost per task" in V4: resolve the chat through `chat_sessions` (or
store the chat at harvest time) and run one read-only check for the possible
omp double count.

### Positive

- Everything about one task is one row instead of five tables, and the new
  part does not depend on code that is about to go.
- One source for the character, one versioning, one undo.
- Agents keep what they learn; the operator sees each step and undoes it
  with one tap. Approval stays only where something can do more than text.
- One reload path for rules, profile and notebook, delivered the way each
  harness was measured to keep it.

### Negative (trade-offs)

| Limit | Effect | Mitigation |
|---|---|---|
| Two things are called "task" until stage 2 | confusion | the old page is "Cards (old)" under "More" |
| The host chat gets a profile only per start | another profile = start again | the picker shows only the default profile there; `mc reload profile` fetches the text now; solved by parallel host chats (ADR-106 §4a) |
| omp gets skills and MCP from the place | the profile lists 7 skills, 6 are loaded | "missing here" before the start, a system line after it |
| A reloaded text is weaker than a start prompt | a rule can be forgotten again | measured delivery per harness; ⋯ shows "last read"; "continue in a new chat" |
| A self-saved skill is lasting influence | an injected instruction from a file or the web can live on | the five rules: one profile, one place until "Seen", visible, one tap back |
| Skills with scripts are not possible | an agent can store instructions only | commands stay plain text that the agent runs with its own rights; scripts need their own ADR |
| Running chats keep their profile version | Undo does not reach them at once | ⋯ shows "running with a withdrawn version" + "continue in a new chat" |
| Cost is an estimate | subscription and local models cost 0; list price is not a bill | always "approx."; caps on scheduled runs are run time and turns |
| A scheduled run can hit a busy place or a box that is off | the run disturbs or hangs | own chat in the container and for omp; on the host skip + card; check the runtime first, skip with a reason, one catch-up run |
| A question from a run does not reach the phone | the run waits | the run pauses and a card leads into the chat (E10) |
| Three migrations in a row (P1, V4, V5) | other migration work waits | planned in that order, each small |
| The chat id is missing until the image and the host start script are updated | `mc reload` answers "unknown chat" | ⋯ says honestly "reload works after the next update" |

### Open measurements

- M1 and M2 for the coding CLI ran on a small model on the host CLI, not in
  a container with the live model. Re-check once in a container before V3
  relies on the tool-output path, including whether a write from the host
  into the container's skills folder triggers the live pickup.
- Whether omp's agent can trigger `/reload-plugins` itself (assumed no; the
  bridge sends it).
- omp's `--append-system-prompt` as a "reload for good" channel (not tested).
- Where the "Newly learned" rows are stored (an existing `notifications`
  table is a candidate, not yet read).

### Way back

A new ADR. Each slice ships alone. The task part is one table and one column
on `chats`; the profile part keeps the old agent fields until V5 has run
and been checked.

## References

- ADR-006 (templates are the source), ADR-085 §4 (task-core freeze),
  ADR-089 R3 (origin rule), ADR-093 (changeable in MC), ADR-102 (direction,
  principle 6), ADR-103 (chat record), ADR-104 (knowledge root), ADR-106
  (everything is a chat), ADR-107 (extension points), ADR-108 (projects for
  chats, pending)
- PRs #1110 and #1111 (sync keeps agent-made skills and plugins), #1112
  (harvest further chats, omp usage keyed by session uuid)
- `backend/app/services/plugin_manager.py` (skill library and sync),
  `backend/app/services/extension_bundle.py` (text-skill checks),
  `backend/app/services/watchdog/task_monitor.py` and
  `backend/app/services/task_runner.py` (old watchers),
  `backend/app/services/claude_chat_runner.py` (further chats),
  `docker/omp-bridge/acp_chat.py` (omp chat driver)
- [docs/extension-points.md](../extension-points.md),
  [docs/harness-matrix.md](../harness-matrix.md),
  [PRINCIPLES.md](../PRINCIPLES.md) §8 rule 4, [ROADMAP.md](../ROADMAP.md)
