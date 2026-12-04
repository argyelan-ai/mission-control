# ADR-051: Loops — Result-Driven Task Loops (Meta-Controller over Tasks)

**Status:** Accepted (2026-07-04) · L1 implemented, L2–L4 planned

_Translated from German 2026-12; content unchanged._

## Context

MC has time-driven repetition (schedules: WHEN) and deterministic
step sequences (workflows: HOW), but no **result-driven** repetition
(UNTIL): "Work through this backlog, round by round, until the goal is reached,
the budget is used up, or a gate stops it." Schedules fire independently
of the result; workflows bypass the task pipeline and have been functionally dead since the
gateway sunset.

> **Removed in E5 (#711):** the workflow/automation/playbook layer and its
> tables are gone (migration `0207_drop_workflow_tables`).

## Decision (Mark's 4 decisions, 04.07.)

1. **Loop = meta-controller over normal tasks.** A loop does not execute anything
   itself: in each round the loop runner creates a normal parent task
   (`create_task_internal`, NO assigned_agent_id → board-lead-first) and
   lets the existing machinery work — ACK, watchdog, review duty,
   approvals. The workflow mistake (own execution path) is explicitly
   not repeated.
2. **Default gate = only on problems/merges.** `human_every_n_rounds` default
   0 (never); merges/destructive actions are gated by the task pipeline itself.
   Escalation via a new approval `action_type="loop_gate"` (Telegram
   quick-resolve works generically).
3. **L1 first** (this ADR): `loops`+`loop_rounds` (migration 0138),
   `LoopRunnerService`, `loop_gate`, minimal `/loops` page, round/
   time budget. Token/USD budget = L3 (requires the cost_collector revival).
4. **Build after the repos merge** (migration 0138 after 0137).

## Mechanics (L1)

**Runner** (`services/loop_runner.py`, singleton next to scheduler/watchdog,
30s tick, per-cycle Redis lock `mc:loop_runner:cycle_lock`):

```
running loop without a running round → start a round (parent task + LoopRound)
running loop with a running round → wait until the task is terminal (done/failed)
Round terminal → evaluate: LoopRound.outcome + report (reflection, deliverables)
  1. Circuit breaker: consecutive_failed_rounds ≥ pause_on_failed_rounds (default 2)
     → status=paused + loop_gate(circuit_breaker) + Telegram
  2. Stop: `"BACKLOG LEER"`/`"ZIEL ERREICHT"` (German parsed keywords; "backlog empty"/"goal reached") in the reflection (stop_on_backlog_empty)
     · max_rounds · max_duration_minutes (checked at round boundaries)
     → status=done
  3. Gate: human_every_n_rounds due → status=waiting_gate + loop_gate
  4. otherwise → next round (brief = goal + backlog + reports of the last 3 rounds)
```

**loop_gate resolve** (`routers/approvals.py`): approved → `running` +
failure streak reset (the runner starts the next round); rejected → `paused`.
Operator actions via the UI (`start/pause/stop`) supersede open loop_gates.

**Guardrails:** 1 active loop per board (409 on start) · every round goes through the full
pipeline gates · round report is a mandatory discipline (persisted on LoopRound,
flows into the next brief) · a deleted round task = failed round
(task-delete endpoints release the nullable loop FKs).

**backlog_source:** `markdown` (embedded list, required field) · `open_ended`
(the lead finds the next item itself) · `project` (open project tasks,
brief instruction; hard query = L2) · `tag` (L2, behaves like
open_ended until then).

## Alternatives

- **Loop as a workflow child:** rejected — workflows bypass the task pipeline
  (dead path since Phase 29).
- **Loop as a schedule variant:** rejected — schedules are time-driven, not
  result-driven; result evaluation/circuit breaker do not fit the model.
- **Gate every round as the default:** rejected (Mark's decision 2) — autonomy
  is the purpose; problems escalate anyway.

## Consequences

- Rounds are fully inspectable (each round = parent task with comments,
  deliverables, git) — `/loops` only links there.
- max_duration is checked at round boundaries; a hanging round is caught by the
  task watchdog, not by the loop runner.
- L2: Telegram round reports, schedule trigger, project/tag hard, gate UI.
  L3: cost_collector revival → token/USD budget. L4: round lessons into the
  knowledge base.
