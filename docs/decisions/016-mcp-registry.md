# ADR-016: MCP Registry + Per-Agent Allowlist (Hybrid Method 1)

## Status
Accepted · 2026-04-18 · key decision 5 replaced and key decision 4 narrowed by ADR-111 (2026-12-12)

_Translated from German 2026-12; content unchanged._

> **Note (2026-12-12): [ADR-111](111-capabilities-page.md) replaces key
> decision 5.** `null` no longer means "all": the per-agent fields
> `cli_skills`, `cli_plugins` and `mcp_servers` hold explicit lists, agents
> still on `null` are pinned to what they have today, and new agents start
> with their template's lists. Key decision 4 (smoke test) no longer starts
> a new code-kind server inside the backend. The registry, the `.mcp.json`
> render and the shared mount stay. This text is unchanged.

## Context

Phase 1 lets Boss file install/uninstall requests for skills and plugins. Phase 2 extends this to MCP servers — but MCP distribution has different challenges:

- **stdio MCPs** need binaries in the container (Python, Node, native tools)
- **HTTP/SSE MCPs** only need a URL + auth header
- **Per-agent assignment** must be consistent with the skill/plugin pattern
- The existing `mission-control` MCP runs on the host — no conflict with the agent registry

## Decision

**Hybrid Method 1 (registry + allowlist + Docker mount):**

- Central registry in `~/.openclaw/mcp-servers/<name>/manifest.json` (MCPManifest schema: name, transport, command/args/env for stdio, url/headers for http/sse)
- New DB field `agents.mcp_servers` (JSON) with the same semantics as `cli_skills`/`cli_plugins` (null=all, []=none, [...]=allowlist)
- `backend/app/services/mcp_registry.py` MCPRegistry service — CRUD + install (npm/github) + JSON-RPC smoke test
- `backend/app/services/mcp_sync.py` mcp_sync — renders `.mcp.json` per agent from registry + allowlist
- Shared Docker mount: `~/.openclaw/mcp-servers:/mc-servers:ro` in all agent containers makes stdio binaries available
- The install executor gets an MCP path with smoke-test rollback (installed → smoke test failed → DB + registry rollback)
- New approval types: `install_mcp`, `uninstall_mcp`
- User-auth admin endpoints: `GET /api/v1/mcp-servers`, `GET /api/v1/mcp-servers/{name}`, `PATCH /api/v1/agents/{id}/mcp-servers`

### Key decisions

1. **Shared mount instead of baking into the image**: `~/.openclaw/mcp-servers` mounted read-only. New MCPs land in the mount → immediately visible in all containers, no rebuild needed.
2. **npm install runs on the HOST**: `MCPRegistry.install(npm:@pkg)` runs `npm install --prefix <registry-dir> <pkg>` on the host. `node_modules/` lands in the mount path → the container sees it under `/mc-servers/<name>/node_modules/`.
3. **GitHub MCPs need a manifest.json in the repo** — phase 2 requirement, prevents guesswork for command/args. Phase 3 could add heuristic derivation.
4. **Smoke test before sync**: JSON-RPC initialize + tools/list. Fail → auto-rollback (DB + registry uninstall). Prevents an "installed but broken" MCP.
5. **Identical allowlist semantics**: the `mcp_servers` field works exactly like `cli_plugins`/`cli_skills` — null/[]/[...]. Null = backward compat (all available).
6. **Admin CRUD is user-auth**: the operator manages via the UI. The install flow for agents runs only via approval (phase 1).
7. **mission-control MCP stays host-local**: Not included in the registry (Docker paths don't fit). Deferred to phase 3 (gateway).

## Alternatives

- **MCP gateway proxy service** (host-side service proxies MCP traffic): Deferred to phase 3, YAGNI. 95%+ of stdio MCPs run with Node/Python/uvx in the `mc-agent-base` image.
- **Bake into the Docker image**: Rebuild for every new MCP, agent restart for every installation. Rejected.
- **Runtime `claude mcp add`**: State drift between DB and `~/.claude.json`. Rejected.
- **Git-tracked registry**: MCP server code can be large (node_modules), bloats the repo. Untracked approach is better.

## Consequences

### Positive
- New stdio MCPs are one `npm install` + DB assignment away — no Docker rebuild
- Boss can have MCPs installed via the existing approval flow — no new security path
- The smoke test catches broken MCPs before they reach agents
- The audit trail via the phase 1 `install_log` also applies to MCPs

### Negative
- A one-time Docker agent restart is needed for the mount — coordination with the operator
- Host-side `npm install` requires Node on the host (present on the Mac Mini)
- stdio MCPs with a non-standard runtime (Swift, Ruby, native libs) don't work via the mount — phase 3 (gateway)
- `~/.openclaw/mcp-servers/` is untracked in Git — disaster recovery needs an additional backup

## References

- Affected files: `backend/app/services/mcp_registry.py`, `backend/app/services/mcp_sync.py`, `backend/app/models/agent.py`, `backend/alembic/versions/0076_agent_mcp_servers.py`
- Commits: 89d6921 → bdc5811 on branch `feature/boss-install-mcp-phase2`
- Related ADRs: ADR-015 (phase 1 install-approval flow)
- Spec: `docs/superpowers/specs/2026-04-18-boss-installation-system-design.md` §5
- Plan: `docs/superpowers/plans/2026-04-18-boss-install-system-phase2-mcp.md`
- Migration: `0076_agent_mcp_servers.py`
