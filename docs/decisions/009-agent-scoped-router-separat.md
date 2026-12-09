# ADR-009 — Agent-Scoped Router Separate from the User Router

**Status:** Accepted
**Date:** 2025 (with the agent-auth feature)
**Scope:** Backend/Auth

_Translated from German 2026-12; content unchanged._

## Context

In MC there are two fundamentally different API consumers:
- **Operator (user)**: accesses all resources via the frontend (tasks, agents, boards, projects). Role-based auth (admin/operator/viewer).
- **Agents (programmatic)**: update their own tasks, read board memory, post comments. Scope-based auth (16 fine-grained scopes).

Question: **One shared router with dual auth, or two separate routers?**

## Decision

**Two separate routers**:
- `backend/app/routers/agents.py` — user-facing: CRUD, provisioning, config. `require_user()` dependency.
- `backend/app/routers/agent_scoped.py` — agent-facing: `/api/v1/agent/*` endpoints. `require_agent()` + `require_scope()` dependencies.

Example: `PATCH /api/v1/tasks/{id}` (user-facing, in `tasks.py`) and `PATCH /api/v1/agent/boards/{board_id}/tasks/{task_id}` (agent-facing, in `agent_scoped.py`) are **different endpoints** with different logic — even though both update a task.

**Agent auth**: PBKDF2 hash (200k iterations) in `agents.agent_token_hash`. Token returned once on `POST /agents`, afterwards only the hash in the DB.

**Scope gating**: every agent-scoped endpoint has `Depends(require_scope(Scope.TASKS_WRITE))`. Without the scope → 403.

**Additionally**: TOOLS.md rendering filters sections by allowed scopes — the agent sees curl examples only for endpoints it is also allowed to use.

## Alternatives

- **A: One router with a dual-auth dependency** → rejected because:
  - Code becomes confusing: every route has to know "am I currently user or agent?"
  - Scope checks and role checks get mixed → security risk
  - An agent could accidentally reach user-only endpoints if the dependency is configured wrongly
- **B: Router prefix as the only distinguishing feature** → rejected because:
  - No real isolation, easy to overlook
  - A developer thinks "let me just extend this endpoint" and introduces a security hole
- **C: GraphQL instead of REST** → rejected because team expertise is REST-based, migration too large

## Consequences

### Positive
- **Clear separation**: "Is this a user or agent operation?" is always obvious
- **Security isolation**: agent endpoints can never accidentally get user scopes (and vice versa)
- **Scope checks in one place**: the `require_scope()` dependency is self-contained
- **Test isolation**: agent tests can ignore user routes completely
- **TOOLS.md generation**: go through one template, render only relevant sections
- **Audit logs clearer**: "agent-request" vs "user-request" recognizable directly from the URL prefix

### Negative
- **Code duplication**: some endpoints exist 2x (once user, once agent) with minimally different logic
- **Documentation duty**: frontend developers + agent prompts have to know which endpoint to use
- **More routes in the Swagger docs**: feels like double the amount
- **Consistency risk**: if the user endpoint changes something, the agent endpoint has to follow (or be explicitly different)

## References

- User routers: `backend/app/routers/agents.py`, `tasks.py`, `boards.py`
- Agent router: `backend/app/routers/agent_scoped.py`
- Scopes: `backend/app/scopes.py` (16 scopes, `require_scope()` factory, `DEFAULT_SCOPES` per role)
- Auth impl: `backend/app/auth.py` (`require_user`, `require_agent`, PBKDF2 verify)
- TOOLS.md filter: `backend/app/routers/agents.py:_generate_tools_md()` + template
- Related: ADR-010 (PBKDF2 cache), ADR-006 (template rendering for TOOLS.md)
