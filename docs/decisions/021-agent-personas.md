# ADR-021 — Agent Personas: Grounded Identities + Shared Reflection Charter

**Status:** Accepted · Partially superseded by [ADR-085](085-head-per-job.md) (2026-09-22) — fixed per-agent roles are no longer the working model; personas stay for paused agents
**Date:** 2026-04-20
**Scope:** Agent Protocol · Template System · Backend/DB

_Translated from German 2026-12; content unchanged._

## Context

After the Claude fleet migration (ADR-019), the SOULs of the nine
worker agents (Rex, FreeCode, Sparky, Davinci, Shakespeare, Tester,
Deployer, Researcher, Henry) were functionally correct, but
**undifferentiated**:

- All sounded like generic "professional AI assistants".
- Reflection comments were often interchangeable — you could not tell from the
  writing style who had reflected.
- Cliché language ("elevate", "seamless", "compelling") flowed freely
  through content tasks.
- Some roles (Davinci ↔ Shakespeare, FreeCode ↔ Sparky, Rex ↔ Tester)
  had overlapping responsibilities without a clear difference in character.

At the same time: the reflection rules lived in three places (SOUL.md.j2
template, agent_scoped.py error message, `_extract_reflection_lesson`
regex) — a change in one place without syncing the others would have
broken silently.

## Decision

Two coupled structural changes:

### 1. Per-agent `persona_section` in the DB

New column `agents.soul_persona_md` (migration 0084, nullable TEXT).
Content: ~80-120 tokens of English text per agent that defines the character
voice. SOUL.md.j2 renders it as the **first substantive block** before the
team charter + role.

The initial seed for the nine agents (migration 0085) is based on the drafts curated in
`docs/superpowers/specs/2026-04-20-agent-personas-draft.md`. **Idempotent:** only NULL values are set — later
hand edits by the operator are not overwritten on re-runs.

Design principles of the personas:
- **English persona, German voice samples** — token efficiency in the
  prompt, comprehensibility for the operator.
- **Grounded, not fantasy** — every persona maps to the real role
  and the real tools (Higgsfield for Davinci, firecrawl for
  Researcher etc.).
- **Explicit anti-AI-slop reflex** — every persona has a
  named forbidden list or a ritual (Shakespeare's
  "cliché list", Tester's "Gotcha" ritual).
- **Clear axes** — FreeCode (cloud/deliberate) ↔ Sparky (local/scrappy),
  Rex (code review) ↔ Tester (function test), Davinci (pixels) ↔
  Shakespeare (words).

### 2. Team Reflection Charter as single source of truth

Five principles (concrete, honoring, team artifact, name gaps,
personal voice within a shared structure) plus the four required fields
(`Was wurde gemacht` / `Was hat funktioniert` / `Was war unklar` /
`Lesson fuer Agent-Memory` — German runtime keywords; "what was done" / "what worked" / "what was unclear" / "lesson for agent memory") now live in **`backend/app/constants.py`**:

```python
REFLECTION_REQUIRED_FIELDS: list[str]
REFLECTION_MIN_CHARS: int = 80
REFLECTION_CHARTER: list[str]
```

SOUL.md.j2 renders them as a shared block (between the team charter and the
role-specific material). The agent_scoped.py error message and the
reflection minimum check import the same constant. If the operator ever changes the
reflection rules, it happens in **one place** — the
template rendering, the error message and (later) the extraction regex
follow automatically.

## Alternatives

- **Hardcode personas directly in SOUL.md.j2:** Rejected — no
  hand edit without a template rebuild. A DB field gives the operator freedom to iterate
  locally.
- **Personas as a separate file per agent in `~/.openclaw/agents/{slug}/`:**
  Rejected — duplicates the template rendering path, makes backup +
  sync more complicated. The DB remains the single source of truth (ADR-006).
- **Reflection rules only in the SOUL template:** Rejected — enforcement
  code + extraction regex are Python and must know the same
  field names. The constants module is the only place where
  template + Python code look together.
- **Complete role module refactor (backend/templates/role_modules/*.j2):**
  Deferred — the scope would be too large for one PR, and the
  `persona_section` approach already covers 80% of the identity differentiation.
  Role modules come as a separate step if needed.

## Consequences

### Positive

- **The team is legible.** You can tell from the writing style who reflected.
  When reading reflection comments the operator can assign the voice directly.
- **Anti-slop is built in.** Every persona has a named reflex
  against cliché language. Shakespeare's cut-list ritual makes the
  defense visible.
- **Reflection rules can be changed atomically.** Field names, min length,
  charter principles — all in one constants file.
- **Idempotently seedable.** The operator can hand-edit a persona afterwards
  without a re-run overwriting the edit.

### Negative

- **Reprovisioning required.** The persona text only lands in the live SOUL.md after
  `sync-config` per agent. Workstream G covers it.
- **Persona drift over time.** If the operator re-roles an agent (e.g.
  Tester takes over Deployer tasks), the persona has to follow. No
  automatic drift detection built in.
- **Additional DB column** (~80-120 tokens/agent × 10 agents ≈ 2kB).
  Trivial.

## Rollout

1. Migration `0084` (column) + `0085` (seed) applied.
2. SOUL.md.j2 renders `{{ agent_persona_md }}` + Team Reflection Charter.
3. `sync-config` per agent → new SOUL lands in the workspace.
4. Observe: reflection comments in the inbox — do they sound like the respective
   persona?

## References

- PRs: #49 (personas + UI intake drafted), #50 (D-full — migrations
  + SOUL refactor + reflection SSoT)
- Plan: `docs/superpowers/plans/2026-04-20-harness-personas-session-handoff.md`
- Spec: `docs/superpowers/specs/2026-04-20-agent-personas-draft.md`
- Key files:
  - `backend/app/constants.py` — `REFLECTION_REQUIRED_FIELDS` + charter
  - `backend/app/models/agent.py` — `soul_persona_md` field
  - `backend/app/services/template_renderer.py` — context injection
  - `backend/templates/SOUL.md.j2` — `{% if agent_persona_md %}` block
  - `backend/app/routers/agent_scoped.py` — reflection enforcement
- Related ADRs: ADR-006 (DB → template SSoT), ADR-019 (Claude fleet),
  ADR-020 (Harness phase 2)
