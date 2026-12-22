# Chat entries — what the ingester stores and a client reads

The ingester (`backend/app/services/chat_core/ingest.py`) turns the lines of a
[chat journal](chat-journal.md) into entries of the chat. A client gets them
from `GET /api/v1/chat-record/chats/{id}/entries` and `…/events`:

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

## Not entries

`message` (a queue), `state`, `alive`, `opened`, `closed` are the material of the chat's state
document (ADR-117 §4) and are not stored here.
