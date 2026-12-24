# Comparing the chat core with today's record

Before `CHAT_CORE_MODE` goes from `shadow` to `on` (ADR-117), this says whether the new record is as good as
today's. By hand (admins only) or once a night by itself; no chat is changed by it:

- `GET /api/v1/chat-record/core/compare?format=text` — the report for reading; without `format`, as JSON
- in the backend container: `python -m app.services.chat_compare --hours 48`
- **once a night by itself** while `CHAT_CORE_MODE` is not `off`: the first record sweep after 03:00 UTC compares **every** conversation
  that has a journal, not only what changed: a difference is said every night until it is gone. `--days 7` shows one line per night. Is
  nothing open but conversations somebody is writing in, it is compared again with the next sweeps, eight times or until 05:00 UTC at
  the latest; an open difference is written down at once and stays. A night is `clean` only when something was compared,
  nothing is unexplained, everything could be checked (also: no conversation MC has is without its files) and no agent that is meant to write journals worked without a
  readable one. Agents whose harness writes none are named as `not covered` and do not count; else it says `differs`, `nothing compared`, `not all could be checked`,
  `not finished` (longer than five minutes, or it failed) or `no result`. Kept are figures, chat ids and kinds of difference, never words
  or titles. `--leave-out <chat id> --reason "…"` names a test chat apart, `--count-again <chat id>` takes that back

`hours` (default 48): only sessions that changed in that time. `chatId`: one chat.

## Three sides

| Side | What |
|---|---|
| the new record | the chat core's entries, from the journal (`docs/specs/chat-journal.md`) |
| today's chat | today's copy of the session, read by today's reader |
| **the agent's own file** | what the harness wrote down itself, read by code that neither record uses (`omp_own_record.py`) |

The first two hang on the same receiver. What is lost there is missing on **both**, and comparing the two
would say "same". So everything in the agent's own file must be in the new record, and where the other two
differ, the agent's file decides who is right.

Compared: messages, thoughts, steps (name, result, end), pictures, file changes, questions and permissions with their
outcome, task lists, notices, summaries, usage figures, times, the order, and the state of the chat against the
daemon's state file and the chat list.

## The verdicts

| Verdict | Meaning |
|---|---|
| same | no difference |
| different, explained | each difference has a reason that was **found in this session**. They are all listed, by kind, with their number and the reason |
| different, NOT explained | something is lost, or nobody has looked at it yet. **Do not switch** |
| not finished yet | an answer is being written, or the new record is still reading. Run it again |
| could not be checked | one of the three sides is missing |

"GOOD" needs every chat to be "same" or "different, explained", and at least one chat. An empty report proves nothing.
A line in the agent's file of a sort the comparison does not know is never passed over: it is "NOT explained".

Decided lines of omp's file: `launch-completion`, `fileMention` (name and number of lines, never the content) and a `branch_summary`
with text must be a notice in the new record. An empty `branch_summary`, notes to the model (`custom`, `developer`, hidden ones,
`ttsr_injection`) and `model_usage` are not shown in a chat; the report counts them as "a note for the model".

The operator's words are MC's: a message or answer without a record in MC, or with other words than the agent heard, is "NOT
explained", and so is one that was taken back and ran. One from before MC kept them is explained.

The end of the report says how long an entry takes from the journal to the new record (gate T4).

## What it cannot see

- What the harness itself never wrote down. Its notices and MC's cards are held against today's chat only.
- Whether today's *database* has everything from today's copy: it reads the copy, because the database follows up to
  ten minutes later.
- A chat that **began in the core** has no other record, so there is nothing to compare. It is no verdict, makes no night unclean, and is
  counted apart (`coreAlone`, only those the report is about). What can be said without another record is said, and
  then the night is not clean: its journal has a hole or a line nobody can use, it is not read to its end, or it is gone.
  A chat that was moved there is still compared
- A session whose journal was switched on in the middle is compared from there on; the report says how many older
  entries that leaves out.
