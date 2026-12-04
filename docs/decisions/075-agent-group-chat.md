# ADR-075 — Multi-agent group chat on comm_v2 threads

**Status:** Accepted
**Date:** 2026-08-20
**Scope:** Backend/DB + Backend/Delivery + Frontend/Sessions

_Translated from German 2026-12; content unchanged._

> Number 075 (not 074): ADR-074 is taken by PR #330 (chat attachments) —
> same collision avoidance as with migration 0180 (open PR first).

## Context

The operator wants groups of arbitrary agents with one mandatory goal: autonomous
research/discussion rounds AND live chatting along, with the result as a history plus a
living document. Three systems were candidates as a foundation: the sessions chat
(ADR-073), the meetings legacy (`agent_meetings`, a Phase-31 stub) and the
comm_v2 thread system (Interaction Model 2.0).

Live findings (2026-08-20): The sessions chat is a read-only mirror of ONE
CLI transcript — structurally not group-capable. The meetings tables have
0 rows, no working delivery path (`_send_and_wait` is a
placeholder) and no UI. comm_v2, by contrast, already carries N readers per thread
today (AgentThreadCursor with a composite PK), including nudge+pull, mentions
and the reply path.

## Decision

**One group = one `Thread(kind="group")` + `agent_groups` config +
`group_members` — no new messaging system.** Participation scope runs through
`thread_scope.message_threads_for_agent` (one rule, delivery AND
right to reply). Delivery is **mention-filtered**: on group threads
an agent only receives messages that mention it; everything else silently advances
the cursor. Only the round engine
(`group_runner`, PR B), the operator's @-mentions and explicit agent @-mentions give the floor —
**agent posts without a mention structurally wake nobody** (storm protection as
structure, not as a throttle). The meetings legacy is buried (the concepts
agenda/rounds/facilitator move to threads); the loop concepts
(max_rounds, budget, circuit breaker, gates, round reports) live on with
identical field names in `agent_groups` — groups absorb loops
in the long run (V3), the loops page stays untouched for now.

> **Removed in E5 (#714):** the meetings legacy (router, service,
> `agent_meetings` / `agent_meeting_messages`) is gone (migration
> `0208_drop_webhooks_meetings`).

Further stipulations (operator, 2026-08-20): no mode switch (behaviour follows
from `status`: idle = live, running = rounds), rounds run **in parallel**
(all speakers at the same time, the lead judges last), the living
result document is V1 (only the lead writes, file under
`~/.mc/references/groups/<slug>/result.md`, snapshot per round in
`group_rounds.doc_snapshot`).

## Alternatives

- **Revive meetings:** A third message schema next to
  `messages`/`task_comments`, dead core, no UI → rejected
  (no_second_lifecycle).
- **Extend the sessions chat:** Transcript tailing is bound 1:1; a room
  would need a shared store, which the model does not have → rejected;
  the sessions *page* remains only the place where it is packaged.
- **Unfiltered delivery (everyone sees everything):** N agents answering each
  other escalate into message storms (cf. port poisoning
  18.08.) → rejected in favour of the mention filter.
- **LLM facilitator as its own call path:** new API cost path,
  model management, can hang → rejected; the moderation LOGIC is code,
  the JUDGEMENT is delivered by the lead as a normal participant turn.

## Consequences

### Positive
- Poll/inbox/reply path and poll.sh stay unchanged; one scope join +
  one payload filter carry the whole group delivery.
- Storm safety is provable (test: post without a mention → nobody woken).
- Budget/gates/rounds coincide with the loops fields → later
  absorption is a move, not a rebuild.

### Negative
- Groups are unhurried: 5s poll + turn-boundary gate — "instant" does not
  exist (system property, to be shown honestly in the UI).
- The budget brakes with a lag (token harvester) — the hard cap
  is max_rounds, never the budget.
- A member added later gets old mentions of their name delivered
  on the first poll (no cursor fast-forward for groups —
  deliberate: otherwise a fresh member would lose the operator's first assignment in the
  5s window after group creation).

## Addendum PR B (same day)

- **Live behaviour simplified (deviation from the plan detail):** V1 creates NO
  `GroupRound(kind="live_impulse")` rows. Live chatting along is pure
  mention-filtered delivery; agent-to-agent chains are capped by an
  anti-ping-pong counter in the reply path (`live_max_turns_per_impulse`,
  counted since the last user/system message — beyond the cap the
  mentions are stripped, the post stays in the log). The budget thus covers
  only autonomous rounds; live chatter runs through the global
  usage telemetry. The `kind` field remains for a later real
  live-round capture.
- **`approvals.board_id` nullable (migration 0182):** group_gate approvals
  belong to a group, not to a board. The global pending list
  still shows them; board-scoped lists simply do not include them.
- **max_rounds counts PER RUN:** `current_round_no` is zeroed on every fresh
  start (resuming an open round keeps the counters);
  `rounds_completed` remains a lifetime statistic.

## Addendum PR C — UI (same day)

- **No mode switch in the interface.** The header shows ▶/⏸/⏹ and the round
  status; whether the group is currently "live" or "autonomous" is read from the
  status, not from a toggle (user decision).
- **Strictly achromatic speakers** (user decision): distinction only via
  avatar + name. Colour is reserved for states.
- **Round dividers via `brief_seq`** instead of text-parsing the brief — the round
  response carries this field for that purpose.
- **Truthful status line:** If the SSE stream is gone, the line says so —
  it never guesses a state. `failed` got its own branch because it would otherwise
  have fallen into the else case `"Bereit"` (Ready) (found in review).
- **Bilingual:** all texts under `sessions.groups` in `messages/de.json`
  AND `messages/en.json` (76 keys, parity checked) — MC is
  German *and* English, hardcoded strings would be a step backwards.
- **One Markdown renderer:** `MarkdownContent` was pulled out of `ChatMessage.tsx` into
  its own module so that the group room and the 1:1 chat do not drift
  apart (behaviour unchanged, existing tests green).

## Addendum live operation — what only real operation showed (2026-08-22)

Four bugs survived the entire test coverage and were only noticed in the first
real run. They are recorded here because they form a pattern: **green tests
check the mechanics, not the environment.**

1. **The lead could not write the result document at all.** The plan
   assumed it would edit it "with normal file tools, no new
   write endpoint needed" — but the references mount in the
   agent containers is **read-only**. Read yes, write never. The
   load-bearing part of the design was impossible. Fix:
   `PUT /agent/groups/{id}/document` (lead only, otherwise 403) plus the verb
   `mc group-doc <id> --file <file>`.
2. **No `mc group-doc`.** The lead ran live into `mc help | grep group`. A
   backend endpoint alone never reaches the containers — the `mc` CLI is baked
   into the agent images.
3. **The lead was not switchable.** A hanging lead shut the group down
   permanently. Fix: `lead_agent_id` can be changed via `PATCH`.
4. **Wrong order of the lead duties:** first document, then verdict.
   If step 1 failed, no verdict ever came — three rounds burned.

## Addendum change of course — the chat is the log, not the product (2026-08-22)

Operator finding after the first complete run: "the agents write
an extreme amount, that overloads the whole chat." Measured: 1600–4900 characters per
post, 30,000–41,800 tokens per round.

It was **not an agent problem**. The round brief demanded source duty, dissent
reporting and a forced format — and said not a word about length. An agent
instructed like that writes an essay; it does exactly what is written. Behind that
lay an unspoken conflation: Hermes' Bot Mode builds a *conversation*,
we build an *assignment with a result* — but had dumped the depth
into the conversation channel.

**Guiding principle:** The chat carries the opinion-forming, the result document carries
the substance.

- Length budget in the brief (2–4 sentences); the lead posts short and writes long
  into the document.
- `PASS` becomes a full-fledged reply (Hermes pattern) instead of the timid
  `"NICHTS NEUES"` (nothing new); the old German form remains valid so that running groups
  with older briefs in the thread do not break.
- If **all** speakers pass, the run ends regularly (`all_passed` →
  `room_settled`) without waking the most expensive turn. This **complements**
  the progress brake, it does not replace it: the partial case (half the round passes,
  the lead nevertheless judges CONTINUE) is still covered only by `continue_stale`. Whoever
  was skipped via timeout does not count as a passer — they are not
  in agreement but unknown.
- Context as a delta (posts 2000 → 400 characters).
- Turn timeout 600 → **900 s**, deliberately against the Hermes template (180 s):
  local engines take long to the first token with long context, and
  our turns include research and tool calls. A cap that is too tight
  costs the round a whole post; waiting only costs time.
- UI: long posts collapse in the room — the safety net for the case that an
  agent ignores the length guideline.

Deliberately **not** taken over from Hermes: "everyone answers when nobody is
mentioned" (breaks the storm protection) and the pure conversation model without a
goal (our mandatory goal is the reason a round ends at all).

## Addendum conclusion — remember, archive, delete (2026-08-22)

Operator finding: "I have no way to delete the groups … when I
accept the results at the end I should be able to decide myself whether I want to delete/archive it with the data or without the data,
only the chat. These results should also be taken into our memory system,
embedded, like the tasks."

Checked and confirmed: there was only `DELETE /groups/{id}/members/{agent_id}`.
A group stayed in the list forever, and the result document existed
solely as a file under `~/.mc/references/groups/…` — it never
showed up in the memory.

**Decision: two separate questions at the conclusion, in this order.**

1. **Does the result go into memory?** As a `BoardMemory` (`source="group"`,
   `memory_type` selectable) plus `index_memory()` — the same storage and the same
   embedding that tasks use. The *goal* moves into the content as well: without it,
   the answer cannot be placed in half a year, and the
   embedding finds it less well.
2. **What happens to the working material?**
   - `archive` → only out of the list; fully readable, reversible. Default.
   - `chat only` → history and read pointer gone, result document stays.
   - `everything` → group, members, rounds, thread and file gone.

**The core is the separation.** An insight may outlive its working material.
If remembering were coupled to "archive", you would have to keep junk
to keep knowledge. Remembering therefore happens BEFORE clearing — if
remembering aborts, nothing is deleted; otherwise you would lose both: the note and
the material from which you could rewrite it.

**`archived_at` is deliberately its own field and not another `status` value.**
`status` describes what the engine does (running, waiting, done); the archive
describes what the operator still wants to see. Mixed in one column,
an archived group would have forgotten its outcome.

A running group is not deleted (409): that would pull the thread out from under agents
mid-turn — they would answer into a 404.

## References

- Affected files: `app/models/group.py`, `alembic/versions/0181_agent_groups.py`,
  `app/services/thread_scope.py`, `app/services/group_service.py`,
  `app/routers/groups.py`, `app/routers/agents.py` (`_group_message_visible_to`),
  `app/routers/agent_scoped.py` (mention resolution + SSE hook),
  `app/comm_constants.py` (THREAD_KINDS+group), `app/redis_client.py`
  (group_events)
- Related ADRs: ADR-051 (loops), ADR-071 (nudge+pull), ADR-072
  (chat adapter), ADR-073 (sessions chat)
- Plan: `~/.claude/plans/wir-haben-ja-vor-enchanted-codd.md` (design round
  with 2 explorers + 3 planners, 2026-08-20)
