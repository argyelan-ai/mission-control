# ADR-072 — ChatAdapter: one contract for the team chat, sender identity as a first-class concept

**Status:** Accepted · Inbound routing partially superseded by [ADR-085](085-head-per-job.md) (2026-09-22) — channels become output-only; the outbound contract stays · partially superseded by [ADR-102](102-cockpit-direction.md) (2026-11-17) — Slack / Telegram are no longer an output channel; the code stays until stage 2 removes it
**Date:** 2026-07-28
**Scope:** Backend/Services · Backend/Config · Backend/Tests

_Translated from German 2026-12; content unchanged._

## Context

The team chat (interaction model 2.0, P2.3/P2.4/P3.1) originated on Telegram,
and its rules also grew there — *inside* the Telegram modules:

- `telegram_outbound.py` (182 lines) consisted almost entirely of
  **channel-neutral** policy: loop protection, skip reasons (internal dispatch
  briefing, migration seed), the ping rule (@operator / question / approval /
  review = loud), the quiet hours 23–07 in the operator's time zone.
  Exactly two lines were channel-specific: the sender prefix and the
  `send_message` call.
- `telegram_inbound.py` contained the routing decision (known room → its
  thread, unknown room → **do not guess**, ask instead, no room → general
  chat = DM with the boss) plus the loop protection when writing.
- `messaging.post_message`, `task_lifecycle`, `routers/tasks`,
  `routers/agent_task_status` and the purge loop in `main.py` called Telegram
  **by name**.

The operator is introducing Slack as a second channel — in the long run as the
main channel, with Telegram to be left muted via a switch. Without a cut, the
Slack adapter would have had to copy these rules: six fan-out points in the
neutral code, two sets of loop protection, two implementations of the quiet
hours. Every rule change would then be due in two places — and the first time
one is forgotten, the chat drifts apart (the channel whose only purpose is that
the operator *misses nothing*).

Requirements: (a) a second channel must **not** have to touch any
channel-neutral file; (b) Telegram behaviour stays exactly the same
(refactoring, no functional rebuild); (c) several channels at the same time,
individually switchable off, clean off state; (d) a net that turns a wrongly
built channel red *before* the rollout.

## Decision

A **`ChatAdapter`** contract following exactly the pattern of the existing
host-harness registry (ADR-064): `Protocol` + registry dict + lookup/catalog —
plus a parametrized TCK following the pattern of ADR-071. Deliberately the same
mechanics, not a second one.

### 1. The contract (`services/chat_adapter.py`)

Only what Telegram does today or Slack will foreseeably need was included:

| Operation | Why it is in the contract |
|---|---|
| `is_enabled()` / `is_configured()` | Two switches, because the existing code had two: room maintenance ran on the feature flag alone, sending additionally on token+chat ID. A single flag would have changed one of the two behaviours. |
| `ensure_room(session, thread)` | One conversation room per thread/project (Telegram topic, in future a Slack channel). Idempotent, `None` = channel not ready (degrade, never throw). |
| `resolve_thread_for_room(session, room)` | The reverse direction. Channel-specific, because the room ID hangs on a channel-owned column (`threads.telegram_topic_id`). |
| `handle_task_done(session, task)` | Make "done" visible on the room (Telegram: `✓ …` + close the thread). |
| `purge_rooms(older_than_days)` | The operator's 30-day rule, executed per channel. |
| `send(room, OutboundChatMessage)` | The only truly channel-specific step of the output. |
| `mirror_message(session, message)` | Channel entry into the neutral pipeline; `BaseChatAdapter` implements it ready-made, a channel does not have to touch it. |
| `capabilities` | `sender_identity` + `rooms` — **only** capabilities on which a contract operation branches today. Buttons and files were deliberately **not** included: no chat operation uses them (approval buttons run outside, via `telegram_bot.send_approval_telegram`). No contract in advance. |

Not in the contract: unpacking incoming payloads (Telegram voice/STT, chat_id
gate, in future Slack signature verification). That differs so much per channel
that a common signature would merely pass a `dict` through — instead the channel
calls the neutral routing decision `chat_inbound.route_inbound()` as soon as it
has room + text.

### 2. Sender identity is a concept of its own, not a formatting detail

The core of the old weakness was in one line:
`text = f"{prefix}: {message.body}"`. Telegram sends everything from the
**same bot**, so the agent name *could* only be text there. Slack can set the
sender name and avatar per message.

Had the contract transported the finished string, Telegram's technical limit
would have become the habit of all channels — Slack would have shown "agent-name: done"
from the MC bot instead of a message *from the agent*. The contract therefore carries
identity as a value (`ChatSender(kind, display_name, agent_id)`); the neutral
pipeline resolves it **once**, the channel renders it. A channel without the
identity capability **degrades it visibly** (Telegram: prefix) instead of
losing it — the TCK checks this law for every adapter. The difference is
operational, not aesthetic: the operator must always know *who* said something.

A `ChatSender is None` means "the channel bot speaks itself" (follow-up question
on an unknown room) — exactly the behaviour the old `_reply` path had.

### 3. Channel switch (`CHAT_CHANNELS`)

`settings.chat_channels` is a comma list (`"telegram"`, `"slack"`,
`"telegram,slack"`). Empty = no explicit selection → every registered channel
may run. On top of that sit the two adapter flags. Two selectors:
`enabled_chat_adapters()` (room maintenance) and `sendable_chat_adapters()`
(sending). The current default is thereby **byte-identical to the existing
behaviour**: Telegram still hangs on `TELEGRAM_TEAM_CHAT_ENABLED`. Muting
Telegram = `CHAT_CHANNELS=slack`; no code disappears. No active channel is a
first-class state: all neutral entry points become no-ops — no throw, no error
log (asserted against `caplog` in the TCK).

### 4. Where what lives now

```
chat_adapter.py   contract + registry + switch + catalog
chat_outbound.py  neutral: skip rules, identity, ping rule, quiet hours, fan-out
chat_inbound.py   neutral: routing decision, general chat, loop-protection kwargs
chat_rooms.py     neutral: fan-out for task-done + purge tick
chat_telegram.py  Telegram: switch, transports, prefix degradation, room mapping
telegram_*.py     unchanged in their task — now behind the adapter
```

The Telegram modules keep their public functions:
`mirror_message_to_telegram` stays the documented injection point (fakes
without network), `telegram_topics.handle_task_done` stays the only place of the
operator's rule on which topic owner gets a `✓`.

### 5. TCK (`tests/test_chat_adapter_tck.py` + `tests/chat_harnesses.py`)

Parametrized over the **registered** adapters. Every adapter needs a harness
(fake transport, room binding, "break the transport") — a registered adapter
without a harness turns the TCK **red**, so that a channel cannot run along
unchecked. Laws checked: identity is carried or visibly degraded · the neutral
rules are used instead of rebuilt (loop protection + ping/quiet hours are
checked *through* `adapter.mirror_message`) · nothing throws with a dead
transport · an unknown room is never guessed · the switch supports several
channels and a clean off state.

## Alternatives

- **Duplicate per channel** (Slack module next to Telegram module, both called
  by `post_message`): cheapest first step, but the rules would exist twice —
  quiet hours, ping rule and loop protection are exactly the places where drift
  goes unnoticed (a silent ping does not report itself). In addition, each of
  the six neutral fan-out points would have gained a second `if` branch.
  Rejected.
- **Replace Telegram instead of abstracting** (Slack in, Telegram out): the
  operator explicitly wants to keep Telegram as a muted second channel (mobile
  fallback, voice-message ingest). Also, the rebuild would have touched the
  running delivery instead of merely rehooking it — risk without need.
  Rejected.
- **Abstract only the send call** (a `send_chat_message(text)` helper): would
  have cemented the prefix string in the contract and thus preserved exactly the
  weakness this ADR removes. Rejected.
- **A single active flag instead of `is_enabled`/`is_configured`**: would have
  changed one of the two existing gates (room maintenance ran without a
  credential check) — i.e. a behaviour change inside a refactoring. Rejected.
- **Inbound payload parsing in the contract** (`ingest(payload)`): Telegram
  brings voice+STT and a chat_id gate, Slack signature verification and events —
  a common signature would be a passed-through `dict` with no meaning.
  Rejected in favour of "channel parses, neutral routes".

## Consequences

### Positive
- A second channel = one adapter file + one registry entry + one test harness.
  No neutral file is touched.
- Sender identity is data; a channel that can do more than Telegram may show
  more, without a string being rebuilt anywhere.
- Several channels at the same time are the normal case of the fan-out, not a
  special case (a failing channel does not drag the others down — tested).
- The rules (loop protection, ping, quiet hours, "never guess") exist exactly
  once and are enforced for every channel *by the TCK*.
- Telegram behaviour unchanged: all existing Telegram tests stay green,
  **without** any of them being touched.

### Negative
- Five new modules instead of two — more files, more jumps when reading. The
  module header of each file therefore states explicitly what is neutral and
  what is channel-owned.
- `post_message(..., mirror_to_telegram=...)` is still called that although the
  parameter is meant channel-neutrally. Renaming would have touched tests and
  callers — deliberate compatibility debt, marked in the docstring. The same
  applies to `main._telegram_topic_purge_loop` and its constants.
- `TelegramChatAdapter.mirror_message` overrides the neutral default
  implementation, only to go through `telegram_outbound.mirror_message_to_telegram`
  (injection point of the existing tests). A new channel should **not** imitate
  this — the base class is the normal case.
- The TCK relies on hand-written fake transports, not on recorded live
  responses like the pane TCK (ADR-071). It does not catch a Slack API change;
  it catches contract breaks. Deliberate difference: an HTTP API breaks
  differently from a TUI pane.

### Where to watch out in future
- Whoever changes a neutral rule changes it in `chat_outbound`/`chat_inbound` —
  **not** in an adapter. An adapter that rebuilds rules is caught by the TCK
  (the sabotage probe verified exactly that).
- Whoever registers a channel must give it a harness, otherwise the TCK is red.

## References

- Affected files: `backend/app/services/chat_adapter.py`,
  `chat_outbound.py`, `chat_inbound.py`, `chat_rooms.py`, `chat_telegram.py`,
  `telegram_outbound.py`, `telegram_inbound.py`, `messaging.py`,
  `task_lifecycle.py`, `routers/tasks.py`, `routers/agent_task_status.py`,
  `main.py`, `config.py`, `backend/tests/test_chat_adapter_tck.py`,
  `backend/tests/chat_harnesses.py`
- Related ADRs: ADR-064 (HostHarnessAdapter — the same registry pattern),
  ADR-071 (adapter contract + TCK — the same test pattern), ADR-061
  (Jarvis Telegram inbound — shares the one getUpdates poller)
- Context: interaction model 2.0 (P2.3 outbound mirror, P2.4 inbound ingest,
  P3.1 topic lifecycle)
