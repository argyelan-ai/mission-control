# ADR-081 — Live on ACP: OMP_DRIVER via per-agent env in the renderer instead of a pane

**Status:** Superseded by [ADR-084](084-omp-acp-harness-property.md) — the name list is replaced by the harness property
**Date:** 2026-09-09
**Scope:** Infra/Runtime (compose_renderer + omp-bridge)

_Translated from German 2026-12; content unchanged._

## Context

The ACP path in the omp-bridge (subtask 2/4, #464) is finished and tested:
`OMP_DRIVER=acp` switches `bridge.py` (`_omp_driver()`, default `native`)
to the stdio JSON-RPC driver (`omp acp`, `acp_client.py`). What was missing was
the mechanism that sets the variable per container — and the decision
whether ACP, instead of a dialog pane, becomes the live gate.

A dialog pane (interactive tmux pane from which the bridge parses TUI output)
was the alternative: visible, but a second parsing path with
its own error class. In 2026 the pane was repeatedly the source of encoder and
collapse bugs (#210 umlauts, sidebar line collapse); ACP eliminates the
class instead of repairing it. At the same time the live-gate switch
should provably hit ONLY the configured agent: a fleet-wide
env flag would have switched every omp agent (probes, experiments)
along with it and made the sabotage test ("another agent stays native")
impossible.

## Decision

1. **ACP instead of a pane** for the live-gate traffic: the agent
   configured in the deployment runs on
   `OMP_DRIVER=acp` from the next recreate.
2. **Rollout via the renderer, per agent:** new function
   `_agent_env_overrides(slug)` in
   `backend/app/services/compose_renderer.py` — it returns
   `{"OMP_DRIVER": "acp"}` exactly when the slug is in the
   deployment config (`OMP_ACP_AGENT_SLUGS` in `.env`, comma list,
   read via `app_config.omp_acp_agents()`); otherwise `{}`. Injected via
   `_ensure_agent_env_overrides()` in `_rewrite_compose`
   (existing services) and `_build_new_agent_block` (additions of new
   cli-bridge agents). The default config is empty: without an entry the
   whole fleet runs on the bridge default `native` — the agent name is in
   the deployment config, never in the code.
3. **Rollback = remove env + recreate.** Strike the slug from
   `OMP_ACP_AGENT_SLUGS` (or manually set `OMP_DRIVER=native` on the
   service — existing entries survive every
   re-rendering unchanged), then `docker compose up -d --force-recreate
   <agent-service>`. Without the env the bridge falls back to `native`; the
   native TUI path is and remains the documented way back.

## Alternatives

- **Fleet-wide `OMP_DRIVER=acp` for all mc-omp-agent services**
  (old patch bbe3b6c, never on main): one line less mechanism,
  but the sabotage test would be empty — "per agent" is provable only
  if a second omp agent is rendered without the variable. →
  Rejected.
- **Dialog pane instead of ACP:** visible progress in the UI, but a second
  parsing path with its own error class (encoder, line collapse,
  reading the pane in the middle of a turn collides with the interrupt ladder context,
  ADR-080). ACP replaces parsing with protocol events. → Rejected.
- **Hard-code the env directly in docker-compose.agents.yml:** gets lost
  at the next render (the renderer writes the file from DB state)
  and drifts from the code. → Rejected.
- **Agent slugs as a dict in the renderer code:** the first draft had the
  slug hard-coded in the code (`_AGENT_ENV_OVERRIDES()`); the review rolled
  it back — fleet names belong in the deployment config, not
  in code, tests or ADRs. → Rejected (this version).

## Consequences

### Positive
- Provable rollout: the sabotage test (second omp agent without
  OMP_DRIVER) is part of the test suite
  (`backend/tests/test_compose_renderer_acp_env_overrides.py`, 15
  cases).
- Rollback is a one-liner without a code deploy (remove the config entry
  + recreate).
- The renderer mechanism is generic: future per-agent env
  switches (other drivers, feature flags) are one config line.

### Negative
- Changing the active agents is a config edit (+ recreate),
  not a click. Deliberately chosen — per-agent env knobs are
  infrastructure, not an agent setting; a DB field would require a
  rendering pass per change anyway.
- As long as an entry is in place, EVERY fleet file renders the
  configured agent on ACP — a "just native for a moment" needs
  the manual service-level override (which survives exactly for that).

## Related

- ADR-045 (omp headless harness), ADR-080 (heartbeat control channel /
  interrupt ladder — works independently of the driver).
- #464/#471/#473: ACP driver, follow-up work, preview channel.
