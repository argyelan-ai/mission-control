# ADR-015 — Install-Approval Flow for Boss

**Status:** Accepted · widened by ADR-111 (2026-12-12)
**Date:** 2026-04-18
**Scope:** Backend/Dispatch | Backend/DB | Frontend/State

_Translated from German 2026-12; content unchanged._

> **Note (2026-12-12): widened by [ADR-111](111-capabilities-page.md).** A
> human (the operator) may now request an install from the capabilities
> page, for one or more target agents as one approval; code kinds (plugins,
> MCP servers) are operator-only, and round 1 adds MCP servers only, as an
> `https` URL or an npm package at an exact version, staged before the card
> and never started inside the backend; GitHub sources and build steps for
> programs are refused. Updates name what they replace. The operator's own
> switch on an existing capability needs no card. The approval contract
> itself moves to the right-hand ADR (ADR-110, pending). Point 7 ("always
> through the inbox") stays for everything new. This text is unchanged.

## Context

Boss (claude-code CLI, host-based orchestrator per ADR-014) regularly finds that Docker worker agents lack capabilities — a research agent without the `web-performance` skill, a dev agent without a particular plugin. So far all install endpoints are user-auth-only: Boss cannot initiate an installation, but can only ping the operator via chat/Discord. This is a bottleneck that limits Boss's autonomy.

## Decision

A new agent-scoped endpoint `POST /api/v1/agent/install-requests` creates approval rows with `action_type in {install_skill, uninstall_skill, install_plugin, uninstall_plugin}` (MCP support follows in phase 2). After the operator approves in the inbox, the `InstallExecutor` calls the **service-layer functions directly** — no user-auth bypass hacks, no privileged tokens for Boss.

### Core decisions

1. **Idempotence** via duplicate detection on `(action_type, target_agent_id, name)` — the same request 2× returns the same `approval_id` (HTTP 200 instead of 201).
2. **Pre-check**: already installed → HTTP 409, no approval noise in the operator's inbox.
3. **7-day TTL** on approvals via `expires_at` — old requests become `expired`.
4. **Service-layer direct** in the executor — `_call_skill_install()` does git clone, `_call_plugin_install()` calls `_bridge_post` (cli-bridge) via a thread executor. No internal HTTP calls.
5. **Auto-rollback** on install failure via `previous_state` in `install_log`.
6. **Allowlist** as a regex in code (`backend/app/services/install_allowlist.py`) — Boss cannot whitelist new sources. Allowed: GitHub `anthropic/obra/getcursor` for skills, `claude-plugins-official` + `github:claude-plugins/*` + `github:anthropic/*` for plugins, `@modelcontextprotocol/*` + `@supabase/*` + `@vercel/*` + `@cloudflare/*` NPM scopes for MCP (phase 2).
7. **Always through the inbox** — no auto-approve, not even for L1 (explicitly decided so by the operator on 2026-04-18).
8. **Scope check via `get_agent_effective_scopes()`** — respects MC's backward compat (scopes=[] = ALL_SCOPES). Boss has scopes=[] → effectively agents:manage.
9. **Uninstall allowed** — Boss may also make `uninstall_*` requests (explicitly decided so by the operator).
10. **Sync lock** per agent: Redis key `mc:agent:{id}:install_lock` TTL 60s before sync-config, prevents a race with manual sync-config calls.

## Alternatives

- **A user token for Boss**: auth hole, one would never know "was that the operator or Boss?" → Rejected.
- **HTTP calls inside the executor**: would need a privileged service token, complex to manage, more surface for errors → Rejected.
- **Auto-approve for L1**: the operator wants full control — even small changes through the inbox → Rejected.
- **MCP gateway proxy in phase 1**: YAGNI — `mc-agent-base` has Python + Node, 95% of stdio MCPs already run via the mount. Deferred until a concrete need.

## Consequences

### Positive
- Boss can have skills/plugins installed for any agent — full self-service after operator OK.
- Every install/uninstall is audit-trailed in `install_log` with a rollback pointer.
- New install types are additive (only add an executor handler + allowlist pattern).
- Request duplicates do not block — the idempotent endpoint makes retry errors forgivable.

### Negative
- Extending the allowlist needs a code change + deploy. Deliberately chosen so — the operator stays the gatekeeper for new trust sources.
- Boss cannot do runtime debugging on other agents' configs — installation is the only write path to other agents (good for audit, more restrictive than free config edits).
- The openclaw agent sync (Henry, Boss himself) is still a no-op in the executor (RPC singleton only accessible in the router layer) — phase 2 can address this via refactoring.

## References

- Affected files: `backend/app/routers/agent_scoped.py`, `backend/app/services/install_executor.py`, `backend/app/services/install_allowlist.py`, `frontend-v2/src/components/shared/InstallRequestCard.tsx`
- Spec: `docs/superpowers/specs/2026-04-18-boss-installation-system-design.md`
- Plan: `docs/superpowers/plans/2026-04-18-boss-install-system-phase1.md`
- Migration: `0075_install_log_and_approval_failure_reason.py`
- Commits: 434a70d → 5703d03 on branch `feature/boss-install-system`
- Related ADRs: ADR-009 (agent-scoped router), ADR-010 (PBKDF2 auth), ADR-014 (Boss host runtime)
