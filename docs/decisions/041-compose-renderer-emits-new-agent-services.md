# ADR-041 — Compose renderer emits service blocks for new cli-bridge agents

**Status:** Accepted
**Date:** 2026-06-23
**Scope:** Infra/Runtime

_Translated from German 2026-12; content unchanged._

## Context

`compose_renderer.render_compose_agents` so far only overlaid **image overrides + vault mounts** onto the agent anchor services already present in the static template (`docker/docker-compose.agents.yml`) (`_rewrite_compose`). A cli-bridge agent **newly created via API/provisioning** (DB row + token + workspace) therefore NEVER got a compose service → no container → the runtime switch failed with `no such service: mc-agent-<slug>` + rollback. As a result, adding a 9th (10th, …) fleet agent was not a pure data/API operation but always required a hand edit to the generator-managed compose file.

This came up concretely when creating the dedicated `blueprint-vision` agent (plan vision for the blueprint calculator).

## Decision

After the existing overlay, `render_compose_agents` **appends a complete service block for every cli-bridge agent whose `mc-agent-<slug>` service does not yet exist in the template** — anchor-based (`*claude-agent-base` or `*openclaude-agent-base`, depending on the resolved image), with the standard env vars (AGENT_NAME, MC_API_URL, `MC_TOKEN=${MC_TOKEN_<ENVKEY>}`, AGENT_VAULT_*, AGENT_SLUG) and volumes (claude-config, mc-servers:ro, workspaces/<slug>, deliverables/<slug>, optional vault:rw). Existing anchor services stay byte-identical (secured by a test).

## Alternatives

- **Hand edit to the compose template per new agent:** Rejected — the file is generator-managed (overwritten on the next switch), error-prone, no API self-service.
- **Pure API operation without a container (manual runtime):** Rejected — then no polling Claude Code agent runs; vision tasks (reading an image) need a real cli-bridge container.

## Consequences

### Positive
- New cli-bridge agents can now be brought up fully via Create → Provision → Runtime switch (self-service), including the container.
- The fleet can be extended arbitrarily without template hand edits.

### Negative / Risks
- The renderer now controls the service definition of new agents — secured by tests (`test_compose_renderer_new_agents.py`): the 8 existing services unchanged, new block correct, YAML valid, no duplicate.

## Verification
6 new tests green; full suite 903 passed (7 pre-existing hermes_skill failures unrelated). Live: `blueprint-vision` got `mc-agent-blueprintvision` + a running container, processes vision tasks.
