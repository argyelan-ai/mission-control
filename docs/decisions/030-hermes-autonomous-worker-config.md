# ADR-030: Hermes Autonomous-Worker Configuration

**Status:** Accepted
**Date:** 2026-05-01
**Related:** ADR-029 (Hermes Worker Foundation), Phase 25 Plans 25-01..25-07

_Translated from German 2026-12; content unchanged._

## Context

ADR-029 established Hermes as a host-side tmux worker. The Phase 25 smoke test (task `8d5cce68`) uncovered 5 configuration gaps that blocked an end-to-end autonomous worker lifecycle:

1. `agent.board_id = NULL` → 403 on board-scoped APIs (`PATCH /agent/boards/{id}/tasks/{id}`)
2. `security.allow_private_urls: false` → Tailscale IP triggers a 60s approval prompt
3. `terminal.env_passthrough: []` → MC_BASE_URL/MC_AGENT_TOKEN vanish in subshells
4. `approvals.mode: manual` + `timeout: 60` → unattended = auto-deny after 60s
5. `mcp_servers.mc.command/args` assembled wrongly (`command=python3, args=[venv-python, script]`) → MCP server does not boot

These gaps are not Phase-25-specific bugs, but a class: **every host-runtime autonomous worker** needs the same settings.

## Decision

Definition of "autonomous host worker" as a configuration bundle:

| Dimension | Setting | Wert |
|-----------|---------|------|
| Backend Provisioning | `agent.board_id` | Auto-assign to the default board if null (`bootstrap_hermes_agent` → `_default_host_agent_board_id`) |
| Hermes Binary Launch | `--yolo` Flag | bypass dangerous-cmd approvals |
| Hermes Config | `security.allow_private_urls` | true |
| Hermes Config | `terminal.env_passthrough` | `[MC_BASE_URL, MC_AGENT_TOKEN, MC_TASK_ID, MC_BOARD_ID, MC_AGENT_ID]` |
| Hermes Config | `approvals.timeout` | 0 (wait indefinitely; made obsolete by --yolo) |
| Hermes Config | `mcp_servers.mc` | command=venv-python (absolute), args=[script-path] (single arg) |
| Worker SKILL.md | Tool-Preference | MCP-first, curl-fallback |
| Bridge Dispatcher | Prompt-Builder | exports MC_TASK_ID + MC_BOARD_ID; references `mc_patch_task` as the ACK mechanism |

Single source of truth for patches: `scripts/hermes-config-patch.py` (idempotent).

## Consequences

**Positive:**
- Re-smoke after Plan 25-07 runs without human intervention ACK→comment→review
- Pattern reusable for future host workers (HERM-FUTURE-01)
- Backend provisioning stays minimal — the board default is DB-driven, not hardcoded
- MCP-first pattern reduces shell-quoting bugs and approval overhead
- The idempotent patcher can be run after every Hermes update without harm

**Negative:**
- `--yolo` bypasses Hermes' own safety logic. Accepted: the worker has a limited scope (workspace), the token can be revoked, MC is a controlled environment.
- The config patcher can break on Hermes major updates if the `_config_version` schema migrates. Mitigation: `pre_update_backup: true` (Hermes' own backup) + `config.yaml.bak-pre-25-07`.

**Security threat refresh (relative to Phase 24 ADR-029):**

- **T-30-01:** `--yolo` lets Hermes also execute destructive commands without approval. Mitigation: Hermes' workspace is isolated (`~/.openclaw/agents/hermes/`); MC_AGENT_TOKEN scopes are developer-restricted (no admin); `rm -rf` outside the workspace at most leads to a Hermes crash, no data loss.
- **T-30-02:** env_passthrough contains the token. Mitigation: Hermes' logs do not scrub the token (see `redact_secrets: false`). Accepted because logs are only visible locally; the Phase 26 soak could enable `redact_secrets: true` as hardening.
- **T-30-03:** The config patcher overwrites user mods. Mitigation: backup to `config.yaml.bak-pre-25-07` before the first patch; the idempotence check prevents unwanted diffs; the test `does_not_clobber_unrelated_keys` protects unrelated keys.

## Alternatives Considered

- **Per-command allowlist instead of --yolo:** would keep approval latency only for unknown commands, but Hermes' allowlist mechanism requires exact command strings (no glob); MC_BASE_URL changes with every Tailscale reconnect → permanent maintenance. Rejected.
- **MCP-only without curl fallback:** more minimalistic, but the Phase 26 soak could experience an mc-mcp.py crash → the curl fallback stays as a safety net.
- **Backend pushes via bridge HTTP instead of the bridge polling MC:** mirror image but more complex (the backend needs a reverse tunnel to the host). Plan 25-06 chose polling. ADR-030 confirms.
- **Hardcoded board_id in the bootstrap:** faster but breaks on board renames/migrations. Resolve-by-name is more robust and dies loudly (warn log) if the board is missing.
