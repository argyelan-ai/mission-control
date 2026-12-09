# ADR-029 — Hermes as host-side tmux worker with its own bridge

**Status:** Accepted
**Date:** 2026-04-30
<!-- Status: Accepted -->
**Scope:** Infra/Runtime, Backend/DB, Backend/Provisioning, Frontend/Runtimes

_Translated from German 2026-12; content unchanged._

## Context

With the v0.8 milestone, Hermes is introduced as the 12th Mission Control agent — an additive pilot that complements the existing agent team (Boss, Henry, 9 Docker agents, Sparky). Hermes is **not** yet another claude or openclaude agent, but brings its own CLI binary (`~/.local/bin/hermes`) with its own state layer (`~/.hermes/`), its own skills and its own internal self-improving loop. The integration into MC must not dilute this independent architecture, but should inherit all existing MC conventions (workspace layout, sessions tab streaming, runtime binding, token routing).

Three core questions had to be answered:

1. **Where does Hermes run?** Docker or host?  Hermes state (`~/.hermes/`) is created natively on the Mac (SOUL.md, skills, internal DB). A Docker container would have to either mirror the state (fragile) or pass it through via bind mount (works, but brings no added value over the host lifecycle). Boss has run as a host worker since ADR-014 — the same pattern is the obvious answer here.
2. **Own bridge or extend cli-bridge.py?**  `scripts/cli-bridge.py` has been explicitly Docker agent config management since ADR-013 (settings.json, plugins, claude-config mirror). Hermes has neither `settings.json` nor Claude Code plugins — extending cli-bridge.py with Hermes special handling would break the clean separation. `scripts/free-code-bridge.py` shows that standalone host-side bridges are the established pattern.
3. **How do we prevent multiple instances?**  Hermes keeps internal state DB files in `~/.hermes/` across sessions. Two Hermes processes running in parallel against the same `~/.hermes/state.db` would corrupt the state — and exactly that could be triggered unintentionally by the existing runtime switch (ADR-027) if someone binds another agent to the Hermes runtime or Hermes itself switches to a second runtime variant. Without a hard stop this is a foot-gun.

Three options for preventing multiple instances were on the table:

- **Hardcoded whitelist** (`if runtime.id == "hermes-vllm": raise ...`) — rejected: not a generic pattern, every future host-side worker would have to be added to the list manually.
- **Per-agent lock flag** (`agents.runtime_locked: bool`) — rejected: couples the lock to the agent instead of the runtime, would be lost on Hermes re-provisioning.
- **Per-runtime single-instance flag** (`runtimes.single_instance: bool`) — chosen: the constraint sits where it arises (the runtime itself knows it cannot tolerate a second instance), and all future host-side workers inherit the pattern automatically without a code change.

## Decision

Hermes is integrated as the 12th agent according to the following six points:

1. **Host-side tmux worker.** Hermes runs as a macOS process in a dedicated tmux session `hermes-worker` (analogous to Boss' `boss-host`). The workspace lives in `~/.openclaw/agents/hermes/` per ADR-022. No Docker container, no container lifecycle.
2. **vLLM provider reuse.** Hermes talks to the same vLLM endpoint that serves Sparky today: `http://192.0.2.10:8000/v1` with `Qwen/Qwen3.6-35B-A3B-FP8`. No new infrastructure, no additional GPU load — Sparky and Hermes share the provider.
3. **Single-instance non-switchable** (single-instance pattern). New DB field `runtimes.single_instance: bool` (default `false`). The Hermes runtime has `single_instance: true`. `services/agent_runtime_switch.switch_agent_runtime` checks before every binding mutation whether the source OR the target has `single_instance=True`, and in that case raises `AgentNotSwitchableError` (HTTP 422). The frontend (`RuntimeSwitchModal.tsx` + `RuntimePill.tsx`) shows such runtimes as disabled with a lock cue. Generic pattern: without any hardcoded mention of Hermes — other future host-side workers inherit it.
4. **NOT in `docker/docker-compose.agents.yml`.** Since ADR-027 this file is generator-managed by `compose_renderer.py` from the DB state and is re-rendered on every cross-image switch. A Hermes entry would be lost on the next switch of another agent — and does not need to be there anyway, because Hermes runs host-side, not in Docker.
5. **Own `scripts/hermes-bridge.py`.** Pattern model: `scripts/free-code-bridge.py`. Responsibilities: load `agent.env`, start `tmux new-session -d -s hermes-worker hermes` with env, health check via tmux session existence, optional re-provision via the MC API. Auto-start at boot via launchd plist `~/Library/LaunchAgents/com.mc.hermes-bridge.plist` (analogous to Boss' `com.openclaw.boss`). No code path shared with `cli-bridge.py` — the Hermes binary differs fundamentally from the claude binary, and cli-bridge.py is Docker agent config management per ADR-013.
6. **Migration 0095** extends `runtimes` with `single_instance` (nullable BOOL, default `false`), seeds the Hermes runtime via `runtimes.json` + `runtime_seeder.py` (idempotent), and INSERTs the Hermes agent row idempotently (`ON CONFLICT (slug) DO NOTHING`) with `agent_runtime='host'`, `runtime_id` pointing to the newly seeded Hermes runtime, `workspace_path='~/.openclaw/agents/hermes'`, `provision_status='provisioned'`.

`runtime_manager.build_runtime_env(rt)` gets a new branch for `runtime.runtime_type == "hermes"`: renders `OPENAI_BASE_URL=http://192.0.2.10:8000/v1`, `OPENAI_MODEL=<rt.model_identifier>`, `MC_AGENT_TOKEN`, `MC_BASE_URL` — **no** `ANTHROPIC_AUTH_TOKEN`. The output lands as `~/.openclaw/agents/hermes/agent.env` with chmod 600. `hermes-bridge.py` sources the file before `tmux new-session`.

## Alternatives

- **Hermes as a Docker agent.** Build its own `mc-hermes-agent` image, line it up in `docker-compose.agents.yml`. Rejected — Hermes state (`~/.hermes/`) is host-native; a container lifecycle brings no advantage, costs a build pipeline + image storage, and the next cross-image switch of a Docker agent would render away the hardcoded Hermes entry.
- **Extend cli-bridge.py.** Build an `if agent.runtime_type == "hermes":` branch into `cli-bridge.py`. Rejected — breaks the clean separation "cli-bridge = Docker config management" and turns every future Hermes bridge change into a Docker bridge change with the corresponding blast radius.
- **Hardcoded whitelist for single instance.** Keep a list `NON_SWITCHABLE_RUNTIME_IDS = {"hermes-vllm"}` in `agent_runtime_switch`. Rejected — not a generic pattern, every new host-side runtime needs a code change.
- **Per-agent lock flag (`agents.runtime_locked`).** Rejected — the lock belongs to the runtime, not the agent; on re-provisioning of the Hermes agent the flag would be lost.
- **Own vLLM instance for Hermes.** Rejected — doubles GPU load + operational complexity without a visible benefit; Qwen3.6-35B-A3B-FP8 handles two workers without problems at pilot volume.

## Consequences

### Positive

- **Additive.** Existing 11 agents (Boss, Henry, 9 Docker agents incl. Sparky) remain unchanged. No refactor of `cli-bridge.py`, `compose_renderer.py` or `docker_agent_sync.py`.
- **Generic single-instance pattern.** `runtimes.single_instance` is not Hermes-specific — the next host-side pilot worker (e.g. future specialized tools) inherits the behavior without a code change.
- **vLLM reuse.** No additional inference server, no additional GPU allocation. Sparky + Hermes share the vLLM endpoint, fitting the pilot phase.
- **Clean separation.** `cli-bridge.py` (Docker config), `free-code-bridge.py` (free-code-specific), `hermes-bridge.py` (Hermes-specific) — three standalone bridges with clear ownership. The operator can patch Hermes without risking Docker agents.
- **Token routing isolated.** The new `runtime_type == "hermes"` branch in `build_runtime_env(rt)` is unit-testable — no mixing with claude/openclaude routing.
- **Frontend learns lock state.** `RuntimeSwitchModal` + `RuntimePill` get a new, generic disabled cue for `single_instance` runtimes — usable for anything that becomes non-switchable in the future.

### Negative

- **Three host-side bridges (Boss plist, free-code-bridge, hermes-bridge).** If the shared part (env loading, MC API client, health check, launchd plist pattern) grows, we have to pull out a refactor into `scripts/_bridge_common.py`. Phase 24 carries this pragmatically self-contained — the refactor is explicitly noted as a v0.9 candidate, not built in.
- **launchd plist documentation debt.** Today there is no documented common plist pattern for host-side bridges. The Hermes plist makes the third entry (Boss, ttyd, Hermes), and `docs/agent-state.md` will have to map the auto-start lifecycle cleanly in future.
- **vLLM single point of failure.** Sparky **and** Hermes hang on the same endpoint. If the vLLM server goes down, both agents are gone. Acceptable in the pilot — but at v0.9 scaling a second instance or a failover must be added.
- **Single instance is runtime-wide.** Whoever registers a second Hermes variant (e.g. with a different model) as a separate runtime in future may have to model `single_instance` differently — e.g. via tag/group instead of a boolean. The boolean is enough for phase 24 + the foreseeable v0.8 horizon.
- **Internal LAN IP in ADR.** `192.0.2.10` is documented in plain text. Same disclosure level as ADR-028; no risk for public repos, but to be abstracted in multi-tenant setups later.

## Implementation

- `backend/alembic/versions/0095_*.py` — migration: `runtimes.single_instance: BOOL DEFAULT false`, Hermes runtime seed (via `runtimes.json` pickup by `runtime_seeder.py`), Hermes agent row INSERT idempotent.
- `backend/config/runtimes.json` — new entry `hermes-vllm` with `runtime_type: "hermes"`, `endpoint: "http://192.0.2.10:8000/v1"`, `model_identifier: "Qwen/Qwen3.6-35B-A3B-FP8"`, `single_instance: true`.
- `backend/app/models/runtime.py` — new field `single_instance: bool = False`.
- `backend/app/services/runtime_manager.py` — `build_runtime_env(rt)` new branch for `runtime_type == "hermes"`.
- `backend/app/services/agent_runtime_switch.py` (§150–285) — `switch_agent_runtime` adds a pre-check on `single_instance`, raises `AgentNotSwitchableError` on violation.
- `scripts/hermes-bridge.py` — NEW, pattern model `free-code-bridge.py`.
- `~/Library/LaunchAgents/com.mc.hermes-bridge.plist` — NEW, auto-start at boot.
- `frontend-v2/src/components/shared/RuntimeSwitchModal.tsx` — disabled state + explanation for `single_instance`.
- `frontend-v2/src/components/shared/RuntimePill.tsx` — lock cue + new `RUNTIME_TYPE_COLOR` entry for `hermes`.

## Related ADRs

- **ADR-027** (Universal Agent ↔ Runtime Binding) — switch service into which the `single_instance` pre-check is hooked.
- **ADR-028** (Runtime Registry DB-only + Session Env Propagation) — `build_runtime_env` helper in which the `runtime_type == "hermes"` branch sits; DB-only registry in which `single_instance` lives as a new field.
- **ADR-022** (`~/.mc/` home + standardized workspace layout) — Hermes inherits the `~/.openclaw/agents/<slug>/` convention.
- **ADR-014** (Boss runs as macOS host process) — model for host-side workers with launchd + tmux.
- **ADR-013** (MC V2 Docker agents live deployment) — defines `cli-bridge.py` as Docker config management; ADR-029 explains why Hermes does not dock onto it.
- **ADR-003** (triple runtime architecture) — Hermes complements the `host` runtime bucket (Boss + Hermes), `cli-bridge` and `openclaw` remain untouched.
