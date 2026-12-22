# Chat commands — what a client may ask of a chat

The other half of [chat-entries.md](chat-entries.md): there a client reads a
chat, here it acts on it (ADR-117 §8). Every command names a **chat**, never an
agent. Written from the client that uses it
(`frontend-v2/src/lib/chatCore/transport.ts`, `session.ts`).

**In the backend** (`backend/app/routers/chat_commands.py`): `cancel`, `requests/{key}/answer`, `mode`,
`attachments`. **Not yet:** the three routes under `messages`; for development
`frontend-v2/scripts/chat-dev/server.mjs` answers all of them.

All paths under `/api/v1/chat-record/chats/{chat}`. Access as for `…/entries`
(a chat that is not yours to see, or deleted, is `chat_not_found`), and on top of it
**admins only**. An archived chat can be read but takes no command: 409 `chat_archived`.

## Two rules for every answer

1. **A command says that it was taken, not what became of it.** What became of
   it comes the usual way: as an entry or in the state document. The client
   shows no result from the answer of a command.
2. **An answer below 500 is certain, no answer is not.** A refusal (4xx) means:
   nothing was done, and `reason` says why. A 5xx, a timeout or a broken
   connection means: nobody knows. So a server that cannot tell whether
   something was done answers with 503, never with a 4xx.

A refusal is `{"detail": {"reason": "<code>"}}` (or `{"reason": "<code>"}`).

## Sending

### `POST /messages`

```json
{"messageId": "<uuid>", "text": "…", "attachments": ["<attachment id>"]}
```

The client makes the id before anything leaves the device and never uses it for
another text.

**200** `{"messageId": "…", "duplicate": false, "delivery": {"state": "queued", "attempt": 1}}`

| Field | Meaning | What the client does |
|---|---|---|
| `duplicate: false` | the message is accepted, or accepted once more (below) | keeps its own bubble until the id appears as an entry or in `state.queue` |
| `duplicate: true` | this id is on its way or done; **nothing was sent again** | says "already with the agent" if the operator had pressed "try again" |
| `delivery` | `queued` · `handed_over` · `ended` (with `reason`) · `lost`, as the chat daemon records it | shows nothing from it |
| `delivery: null` | accepted, and nobody knows more yet: a chat that is just being opened, or an adapter that knows no ids | treats it as accepted: neither an error nor delivered. If the message is nowhere to be seen after a minute, it asks for it |

**The same id again** is delivered again only when the message was `lost`, or its
turn broke off (`turn.reason` is `error` or `interrupted`, `stop_incomplete`
aside). It then keeps its place in the chat and gets the next `attempt`. In every
other case: `duplicate: true`. After an answer without a word (`empty_turn`) the
turn is done; the client sends a **new** id then.

A message is in `state.queue` as soon as it is accepted, and an entry `msg:<id>`
as soon as its turn begins. Between the two it must not be in neither.

### `GET /messages/{id}`

Asked after a send that got no answer, and for an accepted message that shows up
nowhere.

- **200** `{"messageId": "…", "delivery": {…} | null}`: the server has it.
- **404** `message_unknown`: the server is **certain** that it never accepted this
  id. The client then says "not sent" and offers to try again. A server that
  cannot ask the adapter answers 503, and the client asks again.

### `DELETE /messages/{id}`

Takes back a message that has not reached the agent (`queued` or `lost`).

- **200** `{}`: it is out of the queue. The client puts the text back into the
  field.
- **409** `conflict`: the agent has it.
- **404** `message_unknown`: it was not there; for the client the same as taken back.

### `POST /attachments`

One file as `multipart/form-data`, field `file`, before the message is sent.

- **201** `{"id": "…", "name": "a.png", "size": 1234, "mime": "image/png"}`: it
  lies where the agent of this chat can read it. The message names the `id`.
- **413** `too_large` · **415** `unsupported` · **422** `empty_file`.

For the picture of the chat the entry of the message needs its files too:
`attachments: [{id, name, size, mime}]` in the message's `event` and in
`state.queue`. Neither has the field yet.

### `/new` and `/clear`

Sent as a message, they open a **new chat**; the one they were typed in stays as it is.

- **201** `{"messageId": "…", "duplicate": false, "delivery": null, "newChat": {…}}`, `newChat` as in the
  chat list. The client goes there and drops its bubble: no entry and no place in the queue will come.
- The same id again: 201 with the **same** chat and `duplicate: true`.
- 409 `unsupported`: this chat's agent cannot open another one.

## While something works

### `POST /cancel`

Body `{}`. Ends **everything** of the chat that works: the running turn, and
helpers that work on after the reply (`state.canStop`).

- **202** `{}`: the stop is under way. That it is over the client learns from the
  turn entry and `state.lastStop`; until then it says "stopping".
- **409** `nothing_running`: no error for the client, its end is on the way. The server says it only when the
  state **and** the agent say so: a message of a moment ago may run before the state knows it.

Waiting messages are not touched. The client takes them back first, one by one,
so that none of them begins the next turn.

### `POST /requests/{key}/answer`

`key` is the key of the request's entry (`req:…`, percent-encoded).

```json
{"action": "accept", "content": {"colour": "Red"}}
```

`action`: `accept` (with the fields of the question's schema in `content`) ·
`decline` · `cancel` (skipped; at a plan approval it stops the agent).

- **200** `{}`: taken. The card goes when the entry says so.
- **409** `conflict`: it is not open any more, somebody else was faster or its
  turn is over. The client says "already answered".
- **422** `bad_answer`: `content` is missing with `accept`, or does not fit the question. It is still open.
- **409** `unsupported`: a permission (`req:perm:…`), until the stage below.

How a permission is answered (choice, reach) belongs to the stage that shows its
card (ADR-117 §3).

### `POST /mode`

`{"mode": "plan"}`, one of `state.mode.options`.

- **200** `{}`; the switch follows `state.mode.value`, never this answer.
- **409** `agent_busy`: not while a turn runs or a question is open.
- **409** `unsupported`: this chat does not offer that mode. The offer is this chat's own.

## Every refusal

Closed list: a surface translates them all; one it does not know is shown as
"the server refused it".

| Status | `reason` | Where | The client offers |
|---|---|---|---|
| 401 | `signed_out` | everywhere | sign in; the message stays on the device |
| 403 | `not_allowed` | everywhere | try again |
| 404 | `chat_not_found` | everywhere | the chat is gone for good; no further attempt |
| 404 | `chat_record_disabled` | everywhere | nothing: this installation keeps no record of its chats, so there is no chat view |
| 404 | `message_unknown` | messages | see there |
| 409 | `chat_archived` | everywhere | take it out of the archive; the text stays in the field |
| 409 | `unsupported` | everywhere | nothing: this chat's agent cannot do that. Better not offer it (`state.capabilities`, `state.mode`) |
| 409 | `agent_refused` | everywhere | try again: the agent answered and said no, for a reason no other code has |
| 409 | `conflict` | take back, answer | see there |
| 409 | `nothing_running` | cancel | nothing |
| 409 | `agent_busy` | mode | nothing |
| 409 | `message_id_conflict` | send: this id was used for another text | edit |
| 409 | `queue_full` | send | try again |
| 413 | `too_large` | attachments | remove the file |
| 415 | `unsupported` | attachments | remove the file |
| 422 | `bad_answer` | answer | correct the answer; the question is still open |
| 422 | `empty_file` | attachments | remove the file |
| 422 | `too_long` | send: over 20 000 characters | edit; sending the same again cannot help |
| 422 | `install_blocked` · `session_command_blocked` | send: such a command does not go through the chat | edit |
| 429 | `too_many` | everywhere | try again |

401, 403, 404, 413, 415 and 429 need no `reason`: the client then takes the one of this table. A request that is
no JSON of the shape above is a 422 without a `reason`: a mistake in the client, never the operator's.

**No refusal, but no answer:** 503 `agent_unreachable`. The agent did not answer, so **nobody knows whether it was
done**. The client treats it like a broken connection: it says neither "done" nor "failed", and looks at what comes
as an entry or in the state. Sending the same command again is safe for all of them: a second `cancel` or `mode`
changes nothing more, a second answer is a `conflict`.
