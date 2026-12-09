# ADR-069 — Vault token keys on a stable slug scheme (`mc_token_{slug}`)

**Status:** Accepted
**Date:** 2026-07-11
**Scope:** Backend/DB · Backend/Auth · Infra/Provisioning

_Translated from German 2026-12; content unchanged._

## Context

An agent's MC_AGENT_TOKEN lives in the `secrets` vault under a label that
was previously derived from the **name**: `mc_token_{agent.name.lower()}`
(spaces are kept). This is fragile:

- **A rename orphans the key.** A plain PATCH rename does not rotate the token
  and does not re-render Compose — the label keeps pointing at the old
  name. In PR #99, `delete_agent` therefore had to work around two key variants
  (hyphen + space) to catch orphans.
- **Spaces break parsing.** A multi-word agent ("Host Testpilot")
  produced `mc_token_host testpilot`. `start-all.sh` generated an
  env line `MC_TOKEN_HOST TESTPILOT=…` from it, which broke `docker/.env.agents`
  (incident 2026-07-11).
- **Four places** each derived the label on their own (writer, reader, cleanup,
  consumer) — risk of drift.

`Agent.slug` (set on insert via `_agent_fill_slug`, **never** on rename,
only `[a-z0-9-]`, spaces become hyphens) is already the stable identity for
workspace/deliverable paths and the Compose env key. The token vault was the
last name-based piece.

## Decision

The token vault key is derived from the **stable slug**:
`mc_token_{agent.slug}`. Writer and reader both go through the canonical
resolver `fs_service.agent_slug(agent)` (persisted slug + fallback
`name.lower().replace(" ", "-")` for legacy rows). Existing name-based keys
in the DB are renamed in lockstep by Alembic migration **0152**.

Single-word agents are byte-identical under both schemes
(`"rex".lower()` == slug `"rex"`) — only multi-word agents change.

## Alternatives

- **Leave the status quo + keep the delete dual key:** → Rejected. It only treats
  the symptom on delete, not on rename/bootstrap/consumer; the
  space-parsing trap would remain.
- **Key on UUID (`mc_token_{agent.id}`):** → Rejected. Maximally stable, but
  keys become unreadable for humans/debugging, and the Compose env key +
  the `start-all.sh` consumer would have to move to UUID as well (larger
  blast radius). The slug is stable enough (never changes) and stays readable.
- **Change only code, no migration:** → Rejected. Live agents would still have
  name labels; the reader would look for `mc_token_{slug}`, not find the real secret
  `mc_token_{name}` → token gone → `poll.sh` crash loop.

## Consequences

### Positive
- One label scheme for the **token vault**, the same everywhere
  (writer/reader/cleanup/consumer/Compose env key).
- Rename-safe: the slug never changes, writer and delete always agree.
- No more spaces in keys → `.env.agents` parsing can no longer break.
- `delete_agent_token_secret` simplified from dual key to single key.
- The `upsert_agent_token_secret` signature now takes the `agent` object instead of the
  loose name → callers can no longer pass the name wrongly.

### Negative
- **The migration touches live auth.** Deploy only with a backup (`./backup.sh`) and
  `in_progress == 0` (hard rule: no fleet intervention while agents are working).
- **Downgrade is lossy:** a collision merged on upgrade
  cannot be split apart again; orphan keys are left untouched.
- The collision tiebreak (both key forms present from the rename + reset history
  of the **same** agent) picks the newer `updated_at` — in a theoretical
  tie the canonical slug form wins. Deliberately kept simple.
- A **true cross-agent collision** (two different agents derive the same
  slug — `slug` is not unique on the DB side) is detected by `find_slug_collisions`
  and **left untouched + logged** (instead of silently overwriting another agent's
  live token). In practice almost impossible, because the
  cli-bridge container name `mc-agent-{slug}` is already unique in Docker —
  two running agents with the same slug cannot coexist.
- **Not covered (pre-existing):** container/tmux/bridge naming in
  `routers/cli_terminal.py` still derives the slug from the *current name*
  (`name.lower().replace(" ","-")`, ~11 places), not from `agent.slug`.
  Rename-fragile, but outside the vault scope — a separate follow-up
  (unify on `fs_service.agent_slug`).

## References

- Affected files:
  - `backend/app/services/vault_key_migration.py` — pure planner + connection executor
  - `backend/alembic/versions/0152_vault_token_keys_to_slug.py` — migration
  - `backend/app/services/secrets_helper.py:113` (writer), `:146` (delete)
  - `backend/app/routers/internal.py:160` (reader/bootstrap)
  - 10 writer callers (agents.py, agent_scoped.py, approvals.py,
    agent_templates.py, cli_terminal.py, agent_bootstrap.py)
  - `scripts/start-all.sh` — consumer comment updated (functionally identical)
- Tests: `backend/tests/test_vault_key_migration.py` (planner + integration),
  `backend/tests/test_agent_token_vault.py` (writer/reader/delete slug)
- Related ADRs: ADR-063 (onboarding wizard/host provisioning), ADR-033
  (secrets vs credentials), PR #99 (delete cascade, built around exactly this problem)
