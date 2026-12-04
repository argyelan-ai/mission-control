# ADR-020 — Harness Phase 2: `mc` CLI + Dispatch Split + Progress SSoT

**Status:** Accepted
**Date:** 2026-04-20
**Scope:** Backend/Dispatch · Infra/Runtime · Agent Protocol
**Supersedes partially:** ADR-007 (Structured Dispatch Messages) — curl
blocks are out, CLI commands are in

_Translated from German 2026-12; content unchanged._

## Context

After the Claude fleet migration (ADR-019), the dispatch messages
tended to grow again: ACK block + comment protocol +
callback protocol + help request + clarification + error recovery —
together about 2000 characters of pure curl boilerplate per task prompt.
In addition: three parallel progress tracking systems (TaskCheckpoint,
`comment_type='checkpoint'`, TaskChecklistItem) with overlapping
semantics. And: with large dispatch messages "Lost in the Middle"
occurred — important task details were captured worse by Sonnet 4.6.

Three requirements:

1. **Make dispatch leaner.** The agent should get ~1500-2000 characters
   of task prompt, not ~6000-8000.
2. **Consolidate progress tracking.** One place for "what is done,
   what is pending" — no three parallel systems.
3. **The dispatch prompt must not grow with new API endpoints.** A
   CLI can grow without every task prompt getting longer.

## Decision

Three coupled changes:

### A1 — `mc` CLI (stdlib-only Python)

All agent-scoped backend endpoints that cover worker lifecycle actions
are reachable via a 450-line CLI wrapper in the image:

```
mc ack                      # PATCH status=in_progress
mc done / mc review         # PATCH status=done | review
mc blocked --question "..." # PATCH status=blocked + blocker_fields
mc failed --reason "..."    # comment + PATCH status=failed
mc comment <type> "..."     # POST /comments
mc checklist add/done/list  # Checklist CRUD
mc deliverable --title ...  # POST /deliverables
mc question "..."           # POST /clarification
mc help <role> --title ...  # POST /help-request
mc memory search "..."      # GET /me/memory/search (A3)
```

The CLI lives at `/home/agent/.local/bin/mc` in both agent images
(`mc-claude-agent` + `mc-agent-base` for Sparky). The env context
(`TASK_ID`, `BOARD_ID`, `X_DISPATCH_ATTEMPT_ID`) is provided by `poll.sh` via
`tmux set-environment` + `/tmp/mc-context.env`; the CLI
reads both. Retry 3x on 5xx, hard fail on 4xx, clear exit codes.

A **generator test** (`backend/tests/test_mc_cli_endpoints.py`)
breaks CI as soon as a new agent-scoped endpoint has neither a
CommandSpec nor an explicit `SKIP_CLI` entry with a reason. This keeps
the CLI necessarily in sync with the backend.

### A2 — Dispatch message slim-down with a 3-zone budget

Removed from the dispatch message (moved into SOUL): ACK block,
comment protocol, callback protocol, help request, clarification,
error recovery. In: one compact "lifecycle" block with `mc` refs.

Size budget:
- **Target 2000 characters** (optimal)
- **Warn 2500 characters** (log warning)
- **Hard 4000 characters** (graceful degradation: drop optional sections
  in priority order, never cut mandatory sections)

Measure-only logging built in; real DispatchSection assembly comes
as a follow-up.

### A3 — Memory on demand

`_load_dispatch_context` now only attaches the top 3 Qdrant hits (max
800 characters) automatically. Board memory, agent lessons, keyword
lessons, team lessons, intelligence, meeting context are NO LONGER
auto-injected. The agent fetches more via `mc memory search "keyword"`
— new GET endpoint `/api/v1/agent/me/memory/search`.

### A4 — TaskChecklistItem as the single source of truth for progress

- `comment_type='checkpoint'` → migrated to `'progress'` (migration 0082)
- `POST /checkpoint` → **HTTP 410 Gone** (the route stays registered
  for 2 releases for legacy clients, then DELETE)
- The `TaskCheckpoint` table stays as a read-only archive until 3 weeks
  after rollout, then DROP.
- `build_recovery_context()` refactored: only reads
  TaskChecklistItem + the last 5 progress/blocker/feedback/
  resolution comments, compact format with a `← HIER WEITERMACHEN`
  marker (German runtime string; "continue here").

## Alternatives

- **MCP server instead of CLI:** More elegant in theory, but every
  container would need an additional subprocess, dispatch would have
  MCP-specific call rendering. The CLI is a 1-binary deploy via the
  existing image build, no MCP protocol overhead. Will be re-evaluated later as a
  separate ADR when MCP server tooling is more mature.
- **Dispatch stays fully inline curl:** Rejected — the lost-in-the-
  middle effect with growing prompts is empirically measurable.
- **Progress tracking via TaskCheckpoint only:** Rejected —
  TaskChecklistItem has 163 real uses, TaskCheckpoint only 8.
  The major direction of travel was already pro-checklist.

## Consequences

### Positive

- **Dispatch prompt ~50-70% smaller** for worker tasks.
- **The CLI grows cheaply with the backend** — the dispatch prompt stays
  constant, even if 20 new endpoints are added.
- **One progress system** — the checklist is auditable,
  visualizable, LLM-readable.
- **The recovery prompt is more targeted** — `← HIER WEITERMACHEN` marker
  (German runtime string; "continue here") instead of a 10-comment wall.
- **Memory is on demand** — agents pull what they need, instead of
  us speculatively sending along 2000 characters of context.

### Negative

- **Rollout needs an image rebuild** (`scripts/build-agent-images.sh`
  + `docker compose up --recreate-containers`). Until reprovisioning
  (workstream G) runs: new dispatches refer to `mc`, but live
  agents in the old image do not find the command. The hybrid phase is
  safe because the old SOULs still have the curl references.
- **`mc memory search` is a new dependency** — if Qdrant is
  down, the CLI does a 5xx retry and then errors. The backend must be
  robust against that (fail-soft in memory_query.py is currently enough).
- **TaskCheckpoint is kept in parallel for 3 weeks** — minimal
  technical ballast for rollback safety.

## Rollout

1. Migration `0082` (deprecate checkpoint) → `0083` (Henry scopes) →
   `0084` (soul_persona_md) → `0085` (persona seed).
2. Image build + `sync-config` per agent → new SOUL + new
   dispatch messages.
3. Observe: `dispatch_size` log metric. Expectation: worker prompts
   consistently under 2500 characters.
4. After 2 releases: delete the `POST /checkpoint` route.
5. After 3 weeks: drop the `task_checkpoints` table.

## References

- PRs: #47 (workstream A), #48 (B+C), #49 (D-prep + F), #50 (D-full + E + G)
- Plan: `docs/superpowers/plans/2026-04-20-harness-personas-session-handoff.md`
- Key files:
  - `scripts/mc-cli/` — CLI package
  - `scripts/build-agent-images.sh` — image sync + build
  - `backend/app/services/dispatch.py` — `_assemble_with_budget`, `build_recovery_context`
  - `backend/app/routers/agent_scoped.py` — `GET /me/memory/search`, `POST /checkpoint` → 410
  - `backend/alembic/versions/0082_deprecate_checkpoint_comments.py`
  - `backend/tests/test_mc_cli_endpoints.py` — generator test
- Related ADRs: ADR-007 (Structured Dispatch, partially superseded),
  ADR-019 (Claude Fleet Hybrid), ADR-021 (Agent Personas)
