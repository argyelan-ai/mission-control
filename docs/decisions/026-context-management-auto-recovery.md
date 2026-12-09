# ADR-026 — Context Management & Auto-Recovery (CTX + REC merger)

- Status: Accepted
- Date: 2026-04-27
- Phase: 6 (v0.5 Hardening)
- Plans: 06-00..06-07
- Supersedes: none
- Superseded by: none

_Translated from German 2026-12; content unchanged._

## Context

v0.5 Phase 6 combines context management (CTX-01..03) and auto-recovery
(REC-01..03) in one phase, because CTX-01 (per-agent token tracking) provides the signal
that REC needs to tell "stuck because of context overflow" apart from "stuck because of
process crash".

Existing state: `_reset_overflowed_sessions`
(`backend/app/services/watchdog/session_monitor.py:342-409`) calls
`rpc.sessions_reset()` directly — violates the CLAUDE.md "Absolute prohibitions":
gateway reset without a structured recovery recap as the first message. Phase 1 delivered
`runtime_context.get_session_context_for_runtime` for this; CTX-02
must finally use it.

Stale detection (`task_runner._check_stale_in_progress`,
`backend/app/services/task_runner.py:523-694`) escalates directly to the
operator instead of running tiered recovery — this leads to "MC Discord spam without having first tried
to revive the agent".

## Decision

Phase 6 is merge-ready on `gsd/phase-6-context-management-auto-recovery`
(not yet pushed — waiting for the operator's manual smoke test). All 6 v1
requirements (CTX-01..03 + REC-01..03) are marked Complete in REQUIREMENTS.md.
The following 6 building blocks were implemented:

1. **CTX-01** — Docker self-report via `poll.sh` tmux statusline scrape;
   the heartbeat endpoint accepts `context_pct`, derives
   `context_tokens = round(pct/100 * context_max)`. Validation: `0 <= pct <= 100`.

2. **CTX-02** — `_compact_overflowed_sessions` replaces
   `_reset_overflowed_sessions` in a single place. Threshold
   80% → 85%. Flow: checkpoint instruction → 60s wait → reset via
   `get_session_context_for_runtime` (Absolute prohibitions enforcement).

3. **CTX-03** — `agent.compaction` event with a structured detail dict
   (`context_pct`, `total_tokens`, `context_limit`, `checkpoint_summary_received`);
   the existing AgentCard bar stays untouched (threshold contracts in
   `lib/utils.contextColor` are separate concerns — see 06-UI-SPEC.md).

4. **REC-01** — Tiered recovery in
   `task_runner._check_stale_in_progress`:
   - Tier 1: heartbeat probe `asyncio.timeout(10)`
   - Tier 2: per-runtime restart (Docker / host / skip)
   - Tier 3: resume with structured recovery recap (Absolute prohibitions)
   - Tier 4: operator notification via `severity='error'` `emit_event`

5. **REC-02** — Per-runtime branching (existing
   `restart_docker_agent_container` + `_host_agent_lifecycle("restart")`
   are called; cli-bridge / openclaw skip tier 2).

6. **REC-03** — Activity events AS audit log (no new DB table) — 4 new
   event types: `agent.compaction`, `agent.recovery_started`,
   `agent.recovery_tier_complete`, `agent.recovery_failed`. severity='error'
   triggers Discord automatically (existing path in `activity.emit_event`).

## Alternatives

The following options were considered during the phase 6 discuss phase
and rejected:

1. **CTX and REC as two separate phases** — rejected, because CTX-01
   (token tracking) provides the signal that REC needs to tell "stuck because of
   context overflow" apart from "stuck because of process crash". A
   split would extend the tier 1 heartbeat probe of REC-01 to a blind
   restart (no context signal available) and CTX-02 could not safely trigger 85%
   without the tiered recovery fallback.

2. **Dedicated `recovery_history` table instead of activity events** — rejected
   per D-23/D-24 in 06-CONTEXT.md. Activity events satisfy all three
   audit requirements (who/what/when), flow automatically into
   the `/activity/stream` SSE for UI visibility, and trigger
   `severity='error'` → Discord without further code. A dedicated table
   would be an unused parallel structure.

3. **Tier gate on the worker instead of the watchdog** — rejected, because workers
   themselves cannot reliably report "I am stuck" while stuck
   (that is exactly the failure mode). The watchdog must observe externally
   and decide.

4. **Tier 2 as blocking instead of `asyncio.to_thread`** — rejected; the
   docker restart has a 20s subprocess timeout limit, blocking would
   freeze the watchdog tick loop for that duration and delay other stale checks.

5. **Compaction all the time (no threshold)** — rejected, because
   compaction causes non-trivial token overhead (checkpoint prompt
   + 60s wait). 85% is the chosen trade-off between "react as late as
   possible" (use the token budget efficiently) and "act in time"
   (before the 100% stuck state).

## Consequences

**Test count delta (measured at plan 06-07 sign-off):**

| Suite | Plan 05-07 baseline | Plan 06-07 measured | Delta |
|---|---|---|---|
| Backend `pytest -q` | 1330 passed / 1 skipped / 0 xfailed / 0 failed | **1348 passed / 1 skipped / 0 xfailed / 0 failed** | **+18 passed** |
| Frontend-v2 `npm run test:run` | 10 passed / 4 files | **14 passed / 5 files** | **+4 passed, +1 file** |
| Phase 1 race tests `test_dispatch_race.py` | 3/3 green | **3/3 green** | unchanged ✓ |

+14 were expected (5 tiered_recovery + 4 compaction + 3 heartbeat_context_pct
+ 2 redis_keys); +18 measured — plan 06-02 shipped 2 bootstrap tests
(beyond the 3 heartbeat stubs) and plan 06-04 added 2
compaction extras (counter increment + kill-switch path) on top of the
4 original stub flips. Frontend +4 = plan 06-06 (4 ActivityFeed
event-type cases).

**Module diffs (measured via `git diff --stat 649c0336 HEAD`, the phase 6 base commit):**

| File | Lines | Change |
|---|---|---|
| `backend/app/services/task_runner.py` | +216 / -33 | Plan 06-05 — `_run_tiered_recovery` (176 lines incl. docstring) + wiring in `_check_stale_in_progress` |
| `backend/app/services/watchdog/session_monitor.py` | +167 (1 new method) | Plan 06-04 — `_compact_overflowed_sessions` + DEPRECATED marker on `_reset_overflowed_sessions` + 3 class constants |
| `backend/app/redis_client.py` | +14 (2 new keys) | Plan 06-01 — `compaction_lock` + `recovery_inprogress` static methods |
| `backend/app/routers/agents.py` | +10 / -0 | Plan 06-02 — `Field` import, `context_pct` field on AgentHeartbeatPayload, handler write path |
| `backend/app/routers/internal.py` | +5 / -0 | Plan 06-02 — `tokens["CONTEXT_MAX"]` bootstrap key |
| `backend/app/config.py` | +7 / -0 | Plan 06-04 — `context_compaction_enabled: bool = True` kill switch + comment |
| `frontend-v2/src/components/shared/ActivityFeed.tsx` | +7 (4 new map entries + 3 comment lines) | Plan 06-06 — `eventTypeToStatus` map: `agent.compaction` + 3× `agent.recovery_*` |

Total: **+393 insertions / -33 deletions across 7 files** (phase 6
implementation, without tests). Container side
(`docker/shared/poll.sh` + 2× `entrypoint.sh`) additionally +3 / +6 / +6 grep
counts for `context_pct` / `CONTEXT_MAX` (plan 06-03).

**Phase 1 contract:** Race tests `test_dispatch_race.py` stayed 3/3 green across all 8
phase 6 plans — REF-03 behaviour-preservation contract fulfilled.

**Live smoke:** The operator's manual chaos test (plan 06-07 task 3 step 6) is
deferred — structurally everything is verified (see
`.planning/notes/phase-6-success-criteria.md`). The outcome will be added here
once the operator gives "approved".

**Operator merge hash:** To be added here once `gsd/phase-6-context-management-auto-recovery`
has been merged into `main` (per plan 06-07 task 3 sign-off).

Soak observation: a 7-day window after merge will be observed to see whether
`agent.compaction` events show up as auto-maintenance (expectation: 1-3 per
agent per week in normal operation).

## Rollback

Kill switch: `settings.context_compaction_enabled: bool = True` (default on).
Set to False + `docker compose restart backend` → CTX-02 falls back to the
bug-compatible `_reset_overflowed_sessions` (the old method stays in the code as
reference, with a `# DEPRECATED Plan 06-04` marker). REC needs no kill switch
— the stale path stays backward compatible with the approval escalation as the tier 4
fallback.

## References

- `.planning/phases/06-context-management-auto-recovery/06-CONTEXT.md`
- `.planning/phases/06-context-management-auto-recovery/06-PATTERNS.md`
- `.planning/phases/06-context-management-auto-recovery/06-UI-SPEC.md`
- ADR-013 (Docker V2 tmux layout) — window topology untouched
- ADR-024 (Claude process recycling) — recycler complementary to compaction
- CLAUDE.md "Absolute prohibitions" — `get_session_context_for_runtime` mandatory
