# ADR-046 — Lifecycle Safety Watchdog (Silent-Abort Auto-Block)

**Status:** Accepted
**Date:** 2026-07-01
**Scope:** Backend/Task-Runner · Backend/Watchdog

_Translated from German 2026-12; content unchanged._

## Context

An agent can ack a task (`PATCH status: in_progress` → `ack_at` set) and then **go silent**, without ever sending a terminal `PATCH` to `review` / `blocked` / `failed`. Causes: the LLM turn aborts (API error, crash in the TUI, context reset), the agent "forgets" to finish, or it runs into a state it cannot get out of on its own. The task then stays **`in_progress` forever** — it appears in no escalation lane, blocks the phase, and the operator only notices when they happen to look.

This is the **silent-abort bug**. It affects **all runtimes** in principle (cli-bridge Docker + host launchd). **v1, however, closes it only for cli-bridge** — host is a deliberately deferred follow-up (see runtime coverage), because today the host runner provides no liveness signal that is updated *during* a turn. Including it anyway would be a Prime Directive violation.

Today there are two neighboring but incomplete mechanisms:

- `task_runner._check_stale_in_progress` (task_runner.py:811) detects idle `in_progress` tasks (no comment since the role idle threshold) and starts **tiered recovery** (restart + recovery recap). After `MAX_STALE_CHECKS` the circuit breaker (task_runner.py:927-959) emits a `task.stuck` event (severity=error) — **but leaves the task `in_progress` indefinitely**. This missing last rung of the ladder is exactly what we close.
- `watchdog._recover_orphaned_tasks` (task_monitor.py:1236) catches the **other** case: the whole agent process is dead (`last_seen_at` > 30min) → task back to `inbox`. That is **process death**, not a silent abort with a live wrapper.

The hard constraint (**Prime Directive**): An agent that is **genuinely still working** — a long tool call (build, `git clone`, large test run, browser automation) or a long LLM turn — must **never** be wrongly blocked. A false positive that blocks a healthy agent is **worse** than the bug itself.

The core of the difficulty: MC has **no strong liveness signal** for "the LLM turn is thinking right now". The best available signal is `agent.last_task_activity_at` (models/agent.py:149) — it is only stamped on the **working path** of the heartbeat (agents.py:2427-2430), i.e. when poll.sh's `detect_turn-state()` (turn-state.sh) sees working markers in the tmux pane (`esc to interrupt`, `● Bash(`, `✻` spinner). This signal is a **proxy based on tmux pane scraping heuristics** with **documented false negatives** during long reasoning (the "Sparky 12-minute cook" false positive forced poll.sh to raise `STAGNATION_THRESHOLD` from 60s to 180s, poll.sh:52-58). A backend threshold on it must therefore be **considerably more conservative** than the poll.sh window and be **corroborated**.

## Decision

We add a **lifecycle safety watchdog (v1 cli-bridge-gated, Guard 0)** as a new method `_check_stuck_in_progress(session)` in `task_runner.py`, called from `_check_tasks` (task_runner.py:225) **immediately after** `_check_stale_in_progress`. It runs in the existing 60s task-runner tick — **no new asyncio loop, no new `settings.*` interval**.

It blocks a task automatically **only if** **all** of the following conditions are met (predicate in full in §"Predicate" of the design doc), and **only after a nudge tick** (staged escalation, never immediately):

0. **RUNTIME GATE (FP firewall, checked first):** `agent.agent_runtime == "cli-bridge"`. Only this runtime stamps `last_task_activity_at` *during* work (shared/poll.sh bug 13). host / manual / claude-code are **hard-skipped** in v1 — including them would mean blocking a healthy long-runner.
1. `status == in_progress` AND `assigned_agent_id IS NOT NULL` AND `ack_at IS NOT NULL` (the agent really started).
2. No `blocked_by_task_id` (no callback wait), `run_control NOT IN (stopped, manual_hold)`, `review_decision != hold`.
3. No subtasks (parents wait by design), agent **not** `is_board_lead`, `Scope.TASKS_WRITE ∈ effective scopes` (orchestrators/planners out).
4. **WRAPPER ALIVE:** `agent.last_seen_at` fresh (`now - last_seen_at < 2 × heartbeat interval`, floor ≈ 2 min). If `last_seen_at` is **also** stale → process dead → belongs to `_recover_orphaned_tasks` (→ inbox), **not** here.
5. **TURN DEAD:** `agent.last_task_activity_at` stale beyond a **conservative** threshold (`stuck_block_minutes`, default well above the role idle threshold, e.g. 25 min).
6. **CORROBORATION:** no agent-authored `TaskComment` within the same window.
7. **IDEMPOTENCY:** no open `Approval(action_type in blocker_decision|agent_stuck)`, no poll.sh auto-blocker as the last comment, Redis dedup key (24h).

Action on trigger: call **`apply_terminal_unassign(session, task, "blocked")`** (the canonical path — task_lifecycle.py:206-226, written by PR #107/#111 as *mandatory for ALL blocked-setting paths* to prevent the silent cancel loop). For our case (Guard 4 guarantees `blocked_by_task_id IS NULL` = human wait) the helper **keeps** `assigned_agent_id` (task reversible/resumable) and **at the same time releases `agent.current_task_id = None` + sets `agent.run_state = "blocked"`** — so the agent no longer appears busy to Boss/dispatch and the next `/agent/me/poll` cannot trigger the cancel loop. Afterwards set `task.status = "blocked"` (the helper does not set the status itself), `record_task_event(from="in_progress", to="blocked", changed_by="watchdog", reason="stuck_no_terminal_patch")`, an `Approval(action_type="blocker_decision")` with `blocker_type="technical_problem"` + a concrete `blocker_question` to the operator (Telegram + `approval.created` event), plus a `task.stuck` event. This feeds the existing `_check_blocked_tasks` lane (task_monitor.py:684) and the inbox badge.

**Correction to the earlier version:** An earlier draft set `status="blocked"` by hand and deliberately avoided `apply_terminal_unassign` — that was a misreading of the helper. For `blocked` the helper does **not** unassign (it keeps `assigned_agent_id`), but in the human-wait case it releases the agent lock and sets `run_state`. Setting `status="blocked"` by hand left `current_task_id` hanging on the blocked task (agent seemingly busy forever) and risked exactly the cancel loop the helper prevents. For `blocked`, `apply_terminal_unassign` is therefore the prescribed path, not the avoided one.

**Runtime coverage (v1 = cli-bridge only; host deliberately deferred):** An earlier draft claimed "host and cli-bridge are both covered by construction, no runtime-specific branch needed". **This claim is factually wrong and would violate the Prime Directive** — the two DB timestamps are only equivalent if both runners *stamp* them equally *during* work, and they do not:

- **cli-bridge (docker/shared/poll.sh) — IN SCOPE.** shared/poll.sh has the bug-13 fix (2026-05-13, poll.sh:685-701): with an active task it calls `detect_turn_state` and sends `heartbeat "working"` when the pane shows working markers. The endpoint then stamps `last_task_activity_at` on the working path (agents.py:2427-2434). Healthy turn → fresh; silent abort → freezes while `last_seen_at` stays fresh → predicate fires correctly. Includes **Sparky** (openclaude also uses shared/poll.sh) → hence the runtime-aware 45-min default for slow local models.
- **host (Boss/Hermes/Jarvis via launchd) — v1 OUT OF SCOPE.** docker/boss-host/poll.sh does **not** source turn-state.sh (poll.sh:366) and in the steady-state loop sends `heartbeat "idle"` **unconditionally** every 30s (poll.sh:348-353). It sends `heartbeat "working"` exactly **once**, at dispatch (poll.sh:150). With an idle payload and an active in_progress task, the endpoint takes the else branch: it forces `run_state='idle'` and does **not** stamp `last_task_activity_at`. NET: for every host agent `last_task_activity_at` **freezes at ACK time** for the whole turn while `last_seen_at` stays fresh. Guard 13 would therefore fire on **every** host task that runs longer than `stuck_block_minutes`, even though the agent is perfectly healthy — a textbook Prime Directive violation. (Today's fleet is protected only *by accident*, because Boss is `is_board_lead` → Guard 8; we must not rely on that.)
- **manual / claude-code — OUT OF SCOPE.** No working heartbeat → same freeze problem.

**Decision: Guard 0 gates the entire check on `agent.agent_runtime == "cli-bridge"`.** Today there is no host liveness signal that is updated *during* a host turn — so there is nothing safe to key on.

**Prerequisite for later host coverage (follow-up, not this ADR):** port the bug-13 working heartbeat into docker/boss-host/poll.sh (+ Hermes/Jarvis) (source turn-state.sh, `heartbeat "working"` when `detect_turn_state=='working'`, analogous to shared/poll.sh:685-701). Only *then* may Guard 0 be extended to `"host"`.

## Alternatives

- **Alternative A — Fold into `_check_stale_in_progress` (no separate check):** Hang the block rung directly on the circuit-breaker branch (task_runner.py:932). → **Rejected**, because the block condition needs its **own, stricter multi-signal gate** (wrapper alive + turn-dead delta), its **own config knob** (`stuck_block_minutes`) and its **own dedup key**. Folding in would mix the idle-recovery semantics with the terminal-block semantics, and future changes to one path would silently break the other (same reasoning as `_get_ack_timeout_minutes` being deliberately separate from `_get_agent_timeout`, task_runner.py:153-156).

- **Alternative B — Only emit a `task.stuck` event (severity=error), never auto-block:** The current circuit-breaker state. → **Rejected**, because it does **not fix** the bug: the task stays `in_progress`, blocks the phase, and the event disappears in the noise if the operator does not look. The block is the missing **terminal rung** — it moves the task into a lane that actively reaches the operator via Telegram. (At **marginal** confidence the check deliberately falls back to exactly this `task.stuck` event instead of blocking — B remains the safe fallback, not the solution.)

- **Alternative C — Auto-reset to `inbox` (`_recover_orphaned_tasks` pattern):** As with process death, throw the task back into the queue. → **Rejected**, because the agent is **alive** (`last_seen_at` fresh) and the task may be partly done. An `inbox` reset would throw away silent progress and blindly re-dispatch the task (with the risk of the "shortened-prompt reactivation" that CLAUDE.md explicitly forbids). `blocked` **keeps** `assigned_agent_id`, is reversible and notifies the operator — the least destructive action.

- **Alternative D — New dedicated liveness stream (omp-bridge / Redis heartbeat key per agent):** An additional, high-frequency channel (e.g. a Redis TTL key that poll.sh refreshes on every LLM token emission, or a streamed bridge event) providing a **strong** "LLM is alive right now" signal and replacing the weak `last_task_activity_at`. → **Rejected for v1 as too heavy:** There is **no** such Redis liveness key today (redis_client.py:98-137 are only locks + dedup); poll.sh hits `/agent/me/heartbeat`, which only writes to the DB. A new stream would need changes to poll.sh, turn-state.sh, the heartbeat endpoint **and** new Redis infrastructure with its own failure semantics — and would change **nothing** about the basic problem (tmux pane scraping has false negatives during long reasoning), only raise the frequency. The conservative threshold + corroboration + staged nudge on the **existing** DB signals delivers the same false-positive safety without new moving parts. The stream stays noted as **future hardening** (open question) in case the DB signal proves too coarse.

## Consequences

### Positive
- The silent-abort bug is **closed for cli-bridge (incl. Sparky)** — a cli-bridge task that was acked and then went silent is guaranteed to land in an operator-visible lane instead of hanging `in_progress` forever. Also covers **ad-hoc/one-shot tasks without a parent** (the prefilter does not require a parent, leaf detection on the Python side like `_check_stale_in_progress`).
- **No new loop, no new interval:** inherits the 60s tick, the single-worker Redis lock and the task runner's AsyncSession — minimal operational surface.
- **FP-safely gated:** Guard 0 restricts to `cli-bridge`, the only runtime whose `last_task_activity_at` is stamped *during* work. The weak proxy is never assumed of a runtime that does not provide it.
- **Reversible + lock-clean:** `apply_terminal_unassign(…, "blocked")` keeps `assigned_agent_id` but releases the agent lock (`current_task_id=None`, `run_state='blocked'`) — no lost progress, no seemingly-busy agent, no cancel loop.
- **False-positive-safe staging:** nudge first, block only when the condition persists over ≥2 ticks; at marginal confidence only `task.stuck` instead of a block. The threshold override is **floored in code** (never < max(role_idle, 20)).

- **host remains uncovered in v1** (deliberately — see runtime coverage). A silently aborting host agent keeps hanging `in_progress` until the bug-13 port lands in boss-host/poll.sh and Guard 0 is extended. This is the accepted under-coverage in exchange for Prime Directive safety (better an uncovered host case than a wrongly blocked healthy host agent).

### Negative
- **The liveness proxy remains weak.** `last_task_activity_at` is tmux pane scraping with documented false negatives during long reasoning. We compensate with (a) Guard 0 (cli-bridge only, where the signal is stamped at all), (b) a **runtime-aware** default (25 min claude / 45 min slow local models such as Sparky) and (c) corroboration + staging. The dispatch_config override is **floored in code** (`max(override, max(role_idle, 20))`) — an override set too low **can no longer** block a healthy agent (earlier documented as an accepted risk, now enforced + test `test_stuck_block_threshold_override_is_floored`). Residual risk: any change to the poll.sh turn-state detector can shift the calibration — re-check the default for such changes.
- **Latency:** a truly stuck agent is blocked at the earliest after `stuck_block_minutes` + one nudge tick (order of magnitude ~30 min, ~50 min for slow runtimes). This is the deliberate price of false-positive safety.
- **New Redis namespace** (`mc:task_runner:stuck_block:*`) must stay collision-free (grep proof, ADR-026 precedent).
- **Double-trigger risk with poll.sh:** poll.sh can flip the same case to `blocked` on the client side. The idempotency guard (point 7) must catch that, otherwise two blocker approvals for the same task.
- **Optional index:** the DB prefilter only becomes efficient with a partial index `ix_tasks_stuck ON tasks(updated_at) WHERE status='in_progress'` — a schema change (migration). Without it the scan is uncritical at a small task count, though.

## References

- Affected files:
  - `backend/app/services/task_runner.py:225` (hook in `_check_tasks`), `:811` (`_check_stale_in_progress` sibling), `:927-959` (circuit breaker = missing rung), `:67` (`_idle_threshold_for` pattern), `:146` (`_get_ack_timeout_minutes` pattern), `:579` (`_create_dispatch_approval` escalation pattern)
  - `backend/app/services/task_lifecycle.py:40` (`record_task_event`), `:163-226` (`apply_terminal_unassign` — mandatory path for blocked, human wait releases the lock + `run_state='blocked'`, keeps `assigned_agent_id`)
  - `backend/app/services/task_runner.py:848-853` (`_check_stale_in_progress` leaf guard = "no child subtasks" in Python, NOT "has parent" — model for prefilter/Guard 7)
  - `backend/app/routers/agents.py:2427-2434` (heartbeat: `last_task_activity_at` only on the working path; idle else branch forces `run_state='idle'`, does not stamp → reason host is out of scope in v1)
  - `docker/shared/poll.sh:685-701` (bug-13 working heartbeat — cli-bridge IN scope) vs. `docker/boss-host/poll.sh:150,348-353,366` (no turn-state.sh, unconditional idle, `working` only at dispatch — host OUT of scope)
  - `backend/app/redis_client.py:127-137` (RedisKeys `task_runner_stale*` → new `task_runner_stuck_block`)
  - `backend/app/models/task.py:24,60,161,200` (`status`, `ack_at`, `blocked_by_task_id`, `TaskEvent`)
  - `backend/app/models/agent.py:88,146,149` (`heartbeat_config`, `last_seen_at`, `last_task_activity_at`)
  - `backend/app/routers/agent_task_status.py:2124-2182` (blocked side effects: approval + Telegram + lead-notify — pattern for the watchdog action)
  - `backend/app/services/watchdog/task_monitor.py:684` (`_check_blocked_tasks`, target lane), `:1236` (`_recover_orphaned_tasks`, delimitation from process death)
  - `docs/ARCHITECTURE.md` (services table, task lifecycle step 4, ADR overview, change history)
- Related ADRs: ADR-008 (phase-completion watchdog, Redis lock/idempotency pattern), ADR-026 (context management & auto-recovery, tiered recovery system that this check extends), ADR-031 (per-agent idle_timeout — direct precedent "do not kill a healthy long-runner"), ADR-035 (`dispatch_attempt_id`)
- Design doc: `docs/plans/lifecycle-safety-watchdog-design.md`
- External sources: poll.sh:52-58 (Sparky 12-min cook false positive → STAGNATION_THRESHOLD 60s→180s)

## Amendment 2026-07-02 — run_state skip removed (omp zombie incident)

During the OMP go-live a real silent abort (bridge killed by a faulty recycler,
task acked + silent for 70 min) stayed unblocked: the "opportunistic skip" on
``run_state in ('running','recovering')`` skipped the check permanently,
because run_state is a dispatch latch that nobody resets on a silent abort
(non-heartbeating runtimes like omp never float it).
The skip was redundant for heartbeating agents (their working heartbeat
refreshes last_task_activity_at → the threshold never triggers) and
fatal for all others. Removed; regression test
``test_blocks_zombie_despite_run_state_running`` replaces the earlier
inverse test.
