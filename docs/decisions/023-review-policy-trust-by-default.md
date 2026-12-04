# ADR-023 — Review Policy: Trust-by-Default + Reflection Decoupling

**Status:** Accepted
**Date:** 2026-04-20
**Scope:** Backend/Agent-Protocol · SOUL.md · Board-Config
**Supersedes:** — (refines ADR-005, ADR-007)

_Translated from German 2026-12; content unchanged._

## Context

So far, MC has treated two orthogonal mechanisms as a single
gate:

1. **`boards.require_review_before_done`** — a hard-coded gate: every
   task on `mc-dev` MUST go through `review` before it may go to `done`. Rex
   (reviewer) is called for every change — even for typo fixes,
   renames, log lines.
2. **Mandatory reflection** (4-field self-reflection before task completion) — is
   the learning loop: the `Lesson` from the reflection flows into Qdrant
   and is retrieved again in the agent's context at the next similar dispatch.

The problem: in the previous code, the reflection was coupled to
`require_review_before_done=True`. Anyone who sets the board flag
to `False` therefore loses **both** — the Rex review AND the team
learning loop. Conversely, the hard board flag forces Rex into "trivial"
reviews (typos, doc edits) that cost effort without any quality
gain, and stresses the agent queue with an unnecessary round trip.

The operator's wish: "Rex should not have to look at every typo. The
dev should decide when a review is really necessary — and bear the
responsibility for it. But the reflection must NOT
go away — that is our team memory."

## Decision

**Two separate levers, clearly decoupled:**

### 1. Review gate (board flag) — trust by default

`boards.require_review_before_done = False` for `mc-dev`.

- Developer/Tester/Deployer decide **themselves** whether a task goes through
  `review` or directly to `done`.
- Rex is called **opt-in** — via `mc review` when the dev considers it
  necessary.
- The policy text is in `SOUL.md.j2` (shared block `role != "orchestrator"`):
  - **`review` mandatory:** code on `main` (feature/bugfix/refactor),
    new API/schema change, security-relevant, unsure whether the solution
    is right, user test required.
  - **`done` directly OK:** housekeeping, reversible fixes (typo, log),
    research/analysis tasks, agent-local config.
  - **Rule of thumb:** when in doubt, `review`.

Boards that need a hard review gate (e.g. a `production-deploy`
board later) can keep setting the flag to `True` — the code
logic is preserved.

### 2. Reflection (config flag) — always mandatory

`app.config.Settings.enforce_reflection = True` (default).

- Decoupled from the board flag. Applies to **every** closing transition
  (`in_progress → review` or `in_progress → done`).
- Board leads (orchestrators) are exempt — they do not implement,
  they coordinate.
- 4 mandatory fields (`REFLECTION_REQUIRED_FIELDS` in `app/constants.py`),
  at least 80 characters (`REFLECTION_MIN_CHARS`).
- The guard checks: "does a `comment_type=reflection` from the agent exist on
  the task?" — no longer "is it the last comment?". Progress
  updates after the reflection are thus unproblematic.

### 3. Guard refactor (`routers/agent_scoped.py`)

```python
_is_closing_transition = (
    new_status in ("review", "done")
    and task.status not in ("review", "user_test")
)
_reflection_required = (
    _cfg.enforce_reflection
    and _is_closing_transition
    and not agent.is_board_lead
)
```

Rule 2 (board review gate) stays as its own guard — only
its dependency on the reflection is removed.

## Consequences

### Positive

- **Less Rex load:** only tasks that really have to be reviewed
  land with Rex. Typo fixes, docs, renames go directly to
  `done`.
- **Faster turnarounds:** the dev finishes the task → `done` in one
  step, no Rex round trip for trivial changes.
- **Learning loop stays intact:** every closing transition triggers
  the reflection → Qdrant index → retrieval at the next dispatch.
- **Clearly communicated responsibility:** SOUL.md says explicitly when
  `review` is mandatory. The dev knows what is expected.
- **Per-board opt-in:** boards that need a hard gate simply set the
  flag to `True`.

### Negative / risks

- **Judgement call by the dev:** anyone who hits `done` too quickly risks
  bugs landing on `main` unreviewed. Mitigation: clear policy
  rules in SOUL, "when in doubt, review".
- **Backward compatibility:** boards that previously relied on the coupled behavior
  (no board flag → no reflection) now get the
  reflection duty. The default `enforce_reflection=True` makes this
  explicit. Opt-out via an ENV variable is possible.

### Verification

1. `UPDATE boards SET require_review_before_done = false WHERE slug = 'mc-dev';`
2. Added the SOUL.md.j2 review-policy block for `role != "orchestrator"`.
3. All 4 worker agents (FreeCode, Sparky, Tester, Deployer) reprovisioned.
4. Tests: 1020 backend tests pass. `test_predone_validation.py`,
   `test_task_events.py`, `test_workflow_scenarios.py` supplemented with explicit
   reflection posts.

## References

- `backend/app/routers/agent_scoped.py` — Rule-4 guard (decoupled)
- `backend/app/config.py:49` — `enforce_reflection: bool = True`
- `backend/app/constants.py` — `REFLECTION_REQUIRED_FIELDS`, `REFLECTION_MIN_CHARS`, `REFLECTION_CHARTER`
- `backend/templates/SOUL.md.j2` — review policy + self-reflection blocks
- ADR-005 — Board-Lead-First Dispatch (unchanged)
- ADR-007 — Structured Dispatch Messages (unchanged)
