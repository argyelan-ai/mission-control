# ADR-084 — ACP as a property of the omp harness (supersedes ADR-081)

**Status:** Accepted (supersedes ADR-081)
**Date:** 2026-09-15
**Scope:** Infra/Runtime (compose_renderer, harness_compat, config) + Backend/Dispatch (recovery, chat transport)

_Translated from German 2026-12; content unchanged._

## Context

ADR-081 tied the ACP driver (`OMP_DRIVER=acp`) to a list of names:
`OMP_ACP_AGENT_SLUGS=agent-a,agent-b` in the `.env` decided via
`compose_renderer._agent_env_overrides(slug)` / `config.omp_acp_agents()`
who gets the ACP path. The consequence observed on 2026-09-15: a freshly
created agent (an agent's switch to omp/ollama) was not on the
list → no ACP → native TUI path with pane scrape and
composer verification — with four failed attempts as live evidence.
This is the same pattern that ADR-056 had already removed from the code once
with `harness_compat.py`; via ADR-081 it came back through the
deployment configuration.

The native bridge route is not broken, but structurally fragile:
docs/dispatch-path-parity.md (baseline 314c57f) shows that its
mechanisms (TUI injection, `inject_file` composer verification, hook
signal file, pane scrape for context % — lines 20/33/43) rely on
screen detection; all documented gaps (G2–G7) are
closed, but the incident form remains the pane itself. ACP bypasses
the class instead of repairing it (ADR-081, #210 umlauts,
sidebar collapse).

## Decision

**Behaviour is derived from the harness and the runtime capability, never from
the identity of an agent.**

1. **`omp_driver_for(harness)` in `backend/app/services/harness_compat.py`**
   is THE decision point: harness `omp` → `"acp"`, every other
   harness → `"native"`. `compose_renderer._agent_env_overrides(harness)`
   receives the harness (derived via `_harness_for_image(image)` from the
   resolved image, the same signal path as `pick_image_for_harness`) instead of
   the slug.
2. **`OMP_ACP_AGENT_SLUGS` disappears** (settings field, `.env.example`,
   compose passthrough, `config.omp_acp_agents()`). The emergency exit is
   **one for all**: `OMP_DRIVER_DEFAULT=native` (default `acp`) puts
   the whole omp squad back on the native TUI path. The manual
   per-service rollback (`OMP_DRIVER=native` in the service block) survives
   re-rendering unchanged.
3. **Capability matrix per harness** (`HarnessCapabilities` /
   `HARNESS_CAPABILITIES` in `harness_compat.py`), codifies the previously
   scattered conditions:
   | Harness | settings_extras (hooks+statusLine) | shared-mcp mount | host launcher | cli_plugins/cli_skills |
   |---|---|---|---|---|
   | claude | always | yes | yes | yes |
   | openclaude | per runtime protocol (`anthropic`) | no | no | yes |
   | omp | never | no | no | no |
   | kimi | never | no | no | no |
   | hermes/grok | never | no | no | no |
   Consolidated locations: `runtime_protocol(rt) == "anthropic"` in
   `plugin_manager` calls (`agent_scoped.py`, `skills.py`,
   `docker_agent_sync.py` → `settings_extras_for()`), `harness == "claude"`
   in `docker_agent_sync.render_host_launcher_script`, claude-only
   shared-mcp mount in the renderer. Operating Card remains an agent-side
   opt-in (`use_operating_card`), not a harness property.
4. **The switch reports its consequences:** `switch_agent_runtime` attaches a
   visible warning to the `SwitchResult` if the target harness does not support
   CLI plugins/skills (`capabilities_for(...).cli_plugins`) and
   the agent has some assigned — no silent dropping.
5. **Recovery is derived:** the implicit tier-2 skip (a restart kills
   the running ACP turn, measurement 2026-09-14, PR #574) checks
   `omp_driver_for(agent.harness)` instead of the slug union in
   `recovery_tier2_skip_agents()`. The explicit list
   `RECOVERY_TIER2_SKIP_AGENT_SLUGS` remains as an operator opt-out for
   host agents whose bridge driver the backend cannot observe —
   it is an emergency valve, not a behaviour switch.
6. **Guard test** (`backend/tests/test_acp_harness_property.py`): the
   ADR-081 identifiers must not reappear in code and deployment configuration;
   new `*_agent_slugs` settings fields require a whitelist entry.
   The test turns red as soon as a name list is introduced again as a
   behaviour switch.

## Alternatives

- **Keep the name list (ADR-081 status quo):** provable per agent, but
  every new fleet instance forgets the entry → the observed
  outage of the freshly created agent. Rejected.
- **ACP per runtime instead of per harness:** runtime rows are provider
  bindings, not execution modes; the same provider can be used by claude
  (TUI) and omp (ACP). Rejected.
- **Pane repair instead of ACP as the standard:** the native path is closed,
  but every repair is a new parsing path with its own error class
  (ADR-081 rationale). Stays a fallback behind `OMP_DRIVER_DEFAULT`,
  not the standard.

## Consequences

### Positive
- A freshly created agent switching to omp gets the same
  treatment as the whole squad — proven on the new arrival, without configuration.
- One decision point (`omp_driver_for`), one global rollback
  (`OMP_DRIVER_DEFAULT`), no scattered harness/slug conditions.
- Switches to plugin-less harnesses are visibly warned.

### Negative
- The sabotage test "a single agent stays native" is gone —
  rollbacks are now only global or via a manual service entry.
- `OMP_DRIVER_DEFAULT=acp` makes ACP the default for the whole omp fleet;
  existing agents without a list entry switch to ACP on the next recreate
  (counter-check: veterans' behaviour is pinned in the guard test).
