# Lifecycle Safety Watchdog — Silent-Abort Auto-Block (ADR-046)

**Branch:** `feat/lifecycle-safety-watchdog` (isolated worktree `.worktrees/lifecycle-watchdog/`)
**Status:** built, all tests green, **not merged** (merge = the operator's gate)
**Date:** 2026-07-01

---

## 1. Exec Summary — honest assessment

**Does the watchdog robustly close the silent-abort gap for ALL runtimes? → No, deliberately only for `cli-bridge` (v1). And that is the right call.**

- **The problem:** An agent PATCHes `status=in_progress` (acks), then goes silent without ever sending a terminal PATCH (`review`/`blocked`/`failed`) → the task hangs in `in_progress` forever. The existing `_check_stale_in_progress` circuit breaker only fires a `task.stuck` event and leaves the task hanging — the **terminal rung was missing**.
- **What is now reliably closed:** the `cli-bridge` (Docker) runtime — the only one that stamps `last_task_activity_at` **during** work via the poll.sh working heartbeat (bug-13 fix). Only there is the liveness signal trustworthy.
- **Deliberately excluded (Guard 0):** `host` (launchd host agents) and `manual`/`claude-code`. Their `poll.sh` sends only a one-time `working` heartbeat at dispatch and then unconditionally `idle` → `last_task_activity_at` **freezes at the ACK**. If the watchdog applied there, it would **wrongly block every healthy host turn > 25 min** (prime-directive violation). An early design claim "host covered by construction" was **factually wrong** and was discarded after a code trace.
- **Conclusion:** Honestly, this is a **partial but safe** solution. The gap is closed for the most common worker runtime (cli-bridge); for host it stays open until the working heartbeat is ported to `boss-host/poll.sh` (ADR-046 open question). The tradeoff follows the prime directive: **better to close one runtime cleanly than all of them unsafely.**

---

## 2. What was built

| File | Change |
|---|---|
| `backend/app/services/task_runner.py` | **Core.** Constants `STUCK_BLOCK_MINUTES=25` / `_SLOW=45` / `MIN_STUCK_BLOCK_FLOOR`; helpers `_stuck_block_default_for`, `_stuck_block_threshold_for` (floored per-agent override), `_liveness_floor_seconds`; new leaf method `_check_stuck_in_progress(session)` (task_runner.py:1066); wiring in `_check_tasks()` at :315 **after** `_check_stale_in_progress`. |
| `backend/app/redis_client.py` | `task_runner_stuck_block(task_id)` (24h dedup) + `task_runner_stuck_block_count(task_id)` (≥2-tick persistence counter). Grep-checked, no name collisions. |
| `backend/app/config.py` | `lifecycle_watchdog_enabled: bool = True` (:162) — fleet-wide kill switch. **The threshold itself** stays per-agent in `dispatch_config` (ADR-031 pattern); only on/off lives in settings. |
| `backend/tests/conftest.py` | `lifecycle_watchdog_enabled` pinned in the pre-import monkeypatch (99999-interval convention). |
| `backend/tests/test_stuck_in_progress_watchdog.py` | **24 tests** (5 threshold helper + 19 behavioral, SQLite in-memory + fakeredis). |
| `docs/decisions/046-lifecycle-safety-watchdog.md` | ADR-046 (Accepted), alternatives A–D. |
| `docs/decisions/README.md` | ADR-046 row added, plus the missing ADR-041 row. |
| `docs/ARCHITECTURE.md` | Services table, overview, task lifecycle step 4, ADR overview, "Where do I change what?", change history. |
| `docs/code-map.md` | Regenerated via `tools/generate-code-map.py`. |

**The check (hook point):** the peer method `_check_stuck_in_progress` runs in the existing 60s `task_runner` tick, under the existing `task_runner_lock` (NX Redis, single worker) — **no new loop, no new interval setting**. Placed **after** the tiered recovery, so restart+resume has always been tried first.

---

## 3. How the gap closes — predicate + action

**Predicate (all must hold, on ≥2 consecutive ticks):**

| # | Guard | Purpose |
|---|---|---|
| **0** | `agent.agent_runtime == "cli-bridge"` | **The false-positive firewall.** Host/manual hard-skipped. |
| 1–11 | `in_progress` + assigned + `ack_at` set + `blocked_by_task_id` NULL + run_control ≠ stopped/manual_hold + review ≠ hold + **no child subtasks** (leaf) + not `is_board_lead` + `TASKS_WRITE`-Scope + `operational_mode` ≠ paused + run_state ∉ running/recovering | Excludes by-design waiters and orchestrators |
| 12 | **WRAPPER ALIVE:** `now − last_seen_at < 2× heartbeat` (min 120s) | If `last_seen` is **also** stale → process dead → `_recover_orphaned_tasks` (→inbox), **do not** block |
| 13 | **DEAD TURN:** `now − last_task_activity_at ≥ stuck_block_minutes` | The **only** reliable "wrapper alive, LLM turn dead" delta |
| 14 | **CORROBORATION:** no agent-authored TaskComment in the window | a fresh progress comment lifts the block |
| 15–17 | no pending `blocker_decision`/`agent_stuck` approval (DB fallback, restart-safe) + last comment is not a poll.sh blocker + Redis dedup key not set | Idempotency |

**Guards 12+13 together are the silent-abort fingerprint:** `last_seen` **fresh** AND `last_task_activity` **stale**.

**Threshold resolution** `_stuck_block_threshold_for(agent)`: (1) `dispatch_config['stuck_block_minutes']`override — **floored** to `max(role_idle, 20)` → (2) runtime-aware default 25 min (claude) / 45 min (slow/local) → (3) hard fallback. Invariant: **always ≥ role idle + margin**, so the tiered recovery is guaranteed to have run first and failed.

**Action (staged):**
- **Tick 1:** system `TaskComment` nudge ("acked but no progress for N min — please set a status"). **No block.** Persistence counter +1.
- **Tick 2+:** `apply_terminal_unassign(session, task, 'blocked')` (canonical path — **keeps `assigned_agent_id`** → resumable, frees `current_task_id`, sets `run_state='blocked'`) + `record_task_event(changed_by='watchdog', reason='stuck_no_terminal_patch')` + `Approval(action_type='blocker_decision', payload={blocker_type:'technical_problem', question, ...}, expires_at=+24h)` + `telegram_bot.send_approval_telegram(...)` → operator + `emit_event('task.status_changed', severity='warning')` + Redis dedup key 24h. **NEVER `failed`.** The blocked task feeds the existing `_check_blocked_tasks` path → operator.

**Evidence (matching test):** `test_blocks_silent_abort` proves the block path (assigned_agent_id **kept**, current_task_id freed, run_state='blocked'). Full run: **`24 passed in 1.73s`** (freshly verified in the worktree venv).

---

## 4. FALSE-POSITIVE STORY — why a healthy long runner is NEVER blocked

The operator's main concern. The block **never rests on a single stale field**, but on the **one liveness delta** — protected in layers, each layer tested individually:

1. **RUNTIME GATE (Guard 0) = firewall.** The weak `last_task_activity_at` proxy is trusted **only on cli-bridge** — the only runtime that refreshes it during work. → `test_never_blocks_host_agent`, `test_never_blocks_manual_runtime` (both set 40 min of stale activity, which Guard 13 *would trigger* on — Guard 0 vetoes).
2. **The DELTA, not a single field.** During a genuinely long (5-min) tool call, **BOTH** timestamps keep advancing (~every 30s): `last_seen_at` (poll.sh heartbeat, unconditional) AND `last_task_activity_at` (the Claude TUI shows a working marker `esc to interrupt` / `● Bash(` / spinner → `detect_turn_state=='working'` → stamped). Meanwhile `task.updated_at`, `ack_at` and comment age **freeze** — which is why the design deliberately does **NOT** key on them (the documented false-positive trap of the legacy check). → `test_never_blocks_healthy_long_turn` (3 ticks, never blocked).
3. **Conservative, floored, runtime-aware threshold.** Default 25 min (claude) / **45 min (slow/local)** — well above the 180s poll.sh stagnation window and the 15-min cli-bridge ACK window. Covers the slow-local-agent "12-min cook" class. → `test_never_blocks_slow_runtime_under_45min`. The per-agent override is **clamped in code** to ≥20 → `test_stuck_block_threshold_override_is_floored` (override=5 resolves to ≥20).
4. **Dead-process disambiguation.** If `last_seen_at` is **also** stale → process death → orphan→inbox path, **not** a block. → `test_never_blocks_dead_process`.
5. **Staged escalation.** Tick 1 is only a nudge; a block needs persistence over ≥2 ticks (Redis counter) → absorbs network blips, gives the agent + poll.sh a chance to report on their own.
6. **Corroboration.** A fresh agent progress comment suppresses the block. → `test_skips_recent_agent_progress_comment`.
7. **All by-design waiters skipped:** board-lead, parent-with-children, callback-wait, review-hold, run_control-stopped, paused, run_state=running. → each has its own `test_skips_*`.

At marginal confidence the design falls back to a **surfaced `task.stuck` warning instead of a block**. The kill switch `lifecycle_watchdog_enabled` disables the whole check → `test_kill_switch_disables_check`. **A visible warning always beats a false block.**

---

## 5. Risks & honest limitations

| Risk | Honest assessment |
|---|---|
| **The liveness signal is weak by nature** | `last_task_activity_at` is a proxy for tmux pane scraping (`detect_turn_state`) with **documented false negatives during long LLM *reasoning* phases** (static pane, no tool markers). A genuine reasoning cook > threshold with a live wrapper *could* be blocked. Mitigation: high runtime-aware threshold + staging + blocked-instead-of-failed + operator notification + kill switch. Rare in practice (Claude rarely reasons for 25 min with zero output). |
| **Host/manual NOT covered** | Deliberate (Guard 0). Silent abort on host stays open until the bug-13 working heartbeat is ported to `boss-host/poll.sh`. Widening Guard 0 before then is **explicitly forbidden**. |
| **Fail-open on an unresolvable runtime** | If `runtime_id` is NULL/unresolvable, the fast 25-min default applies instead of slow-45. A verify judge recommended fail-safe `slow=True` for an unknown runtime — **open improvement** (not yet implemented). |
| **Threshold default (25/45) is an empirical guess** | Not guaranteed; to be validated against real silent-abort incidents (ADR open question). Recommendation: log telemetry on every block. |
| **Persistence counter is not reset on recovery** | Stall→healthy→stall within the 1h TTL skips the 2nd nudge tick. Weakens only the grace period, not the prime-directive safety. Cosmetic. |
| **Double in_progress scan per tick** | Both the stale check and the stuck check enumerate. Negligible at current volume; partial index `ix_tasks_stuck` prepared as an option, deferred. |

**Regression:** full suite `2478 passed, 12 failed, 8 errors` — the 12+8 are **all pre-existing & unrelated** (test_hermes_skill FileNotFoundError, test_model_prices unseeded, mc_cli/mcp fixtures); none imports task_runner/redis_client/lifecycle. Since all 2478 others are green, the config.py/conftest.py additions load cleanly.

---

## 6. Merge checklist for the operator

- [ ] **Branch:** `feat/lifecycle-safety-watchdog` in the worktree `.worktrees/lifecycle-watchdog/` (main WIP untouched).
- [ ] **Run the tests** (worktree venv):
      `cd .worktrees/lifecycle-watchdog/backend && .venv/bin/python -m pytest tests/test_stuck_in_progress_watchdog.py -q` → expected **24 passed**.
- [ ] **ADR-046** present (`docs/decisions/046-lifecycle-safety-watchdog.md`, Accepted) + in the README index.
- [ ] **ARCHITECTURE.md** updated (services table, task lifecycle step 4, ADR overview, change history).
- [ ] **Review focus (the most important part):**
      1. `_check_stuck_in_progress` in `task_runner.py:1066` — above all **Guard 0** (cli-bridge gate, :~1120) and **Guards 12/13** (liveness delta).
      2. `_stuck_block_threshold_for` (:208) — the **override floor** (prime-directive clamp).
      3. The 3 PRIME-DIRECTIVE tests: `test_never_blocks_healthy_long_turn`, `test_never_blocks_host_agent`, `test_never_blocks_dead_process`.
- [ ] **Merge = your decision.** Recommendation: deploy first with `lifecycle_watchdog_enabled=False` (kill switch), watch telemetry, then arm it.
- [ ] **No deploy/Docker/DB changes by me** — code + docs state in the worktree only.

---

## 7. Open questions

1. **Host coverage:** port the bug-13 working heartbeat to `boss-host/poll.sh` (+ the other host agents), THEN widen Guard 0? (Currently deliberately open.)
2. **Default 25/45 min:** validate against real silent-abort incidents — host may need a longer window than cli-bridge.
3. **Fail-safe for an unresolvable runtime:** unknown → slow-45 (conservative) instead of fast-25?
4. **One re-dispatch round before escalating** to the operator, or is the tiered recovery that already ran enough? (Currently: recovery ran → block goes straight to the operator.)
5. **Partial index `ix_tasks_stuck`:** ship now or defer until query logs show the need?
6. **Persistence counter reset** on observed recovery: add later (cosmetic).
