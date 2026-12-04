# ADR-064 — HostHarnessAdapter: generic adapter layer for host-agent runtime binding

**Status:** Accepted
**Date:** 2026-07-07
**Scope:** Backend/Provisioning, Backend/Runtime, Infra/Host-Bridge, Frontend/Runtimes

_Translated from German 2026-12; content unchanged._

## Context

Hermes (`harness=hermes`, host-side tmux worker, see ADR-029) was bound to a local Spark vLLM runtime
— but only **cosmetically**: `agent.env` correctly got `OPENAI_BASE_URL`/`OPENAI_MODEL`
written, but the Hermes binary does not read these env vars. It takes exclusively
`~/.hermes/config.yaml` (`model.provider`/`model.base_url`/`model.default`). Result: Hermes ran
permanently on `ollama-cloud/kimi-k2.6` in practice, regardless of what the bound runtime actually
served.

Three concrete gaps towards the "automatically follows the served model" vision (analogous to `omp`'s
`mc-openai` provider + runtime watcher, ADR-054):

1. **Config render:** Nothing wrote provider/model/endpoint into Hermes' native config.
2. **Auto-forward:** `runtime_propagation.mark_agents_for_sync()` hard-skipped host agents
   (`if agent.agent_runtime != "cli-bridge": continue`) — model-drift events from the runtime watcher
   (ADR-054) never reached host agents as a reload, only as an information-free activity event.
3. **Rebinding:** Host agents threw `AgentNotSwitchableError` (422) on every switch attempt —
   `single_instance` (ADR-029) blanket-blocked every binding change, not only the actually
   dangerous parallel instance.

The Hermes bootstrap logic (`build_hermes_agent_env`, `bootstrap_hermes_agent`) was also hard-wired
Hermes-specifically in `agent_bootstrap.py`, and the provisioning dispatch in `routers/agents.py`
branched via `if runtime.runtime_type == "hermes": ... else: raise` — not a pattern that could be
extended to a second host harness (e.g. Claude Code with a custom API endpoint) without touching the
Hermes path.

## Decision

A generic **`HostHarnessAdapter`** layer encapsulates the only variability between
host CLIs: their native config surface and their reload mechanism. Everything else (launchctl,
`agent.env` write, workspace layout) stays shared.

### 1. Adapter interface + registry (`backend/app/services/host_harness_adapter.py`, new)

```python
class HostHarnessAdapter(Protocol):
    harness: str          # "hermes" | "claude" | ...
    protocol: str         # "openai" | "anthropic"

    async def build_agent_env(self, agent, runtime, token, *, session) -> dict[str, str]: ...
    async def bootstrap(self, session, agent, runtime) -> dict[str, Any]: ...
    async def reload(self, agent) -> dict[str, Any]: ...

HOST_ADAPTERS: dict[str, HostHarnessAdapter] = {"hermes": HermesAdapter()}

def get_adapter(harness: str | None) -> HostHarnessAdapter | None:
    ...
```

`HermesAdapter` delegates `build_agent_env`/`bootstrap` unchanged to the existing
`build_hermes_agent_env`/`bootstrap_hermes_agent` functions (no behaviour change, just a move behind
the interface) and `reload` to the already existing `_host_agent_lifecycle(agent, "restart")` path
(`routers/cli_terminal.py`, SSH → `hermes-bridge` `/restart`).

`sync_host_agent_model(agent, runtime, *, session)` is the auto-forward building block: it reads the
existing `agent.env`, overwrites **only the `OPENAI_*` keys** from
`build_runtime_env(runtime, session)` and writes the file back. `MC_AGENT_TOKEN` and all
other existing keys stay untouched — a model sync must never
regenerate the auth token.

### 2. Native config render — Hermes `custom` provider (host side)

`scripts/hermes-config-patch.py` gets a `_model_patches_from_env()` branch: it reads
`OPENAI_BASE_URL`/`OPENAI_MODEL` from the (already sourced) `agent.env` and patches
`model.provider=custom` + `model.base_url` + `model.default` in `~/.hermes/config.yaml`. Hermes has
a built-in `custom` provider that reads `model.base_url` directly — no `providers` entry
needed.

**Guard:** if one of the two env vars is missing, the `model:` block stays untouched — a deliberate
manual config (e.g. cloud) is not overwritten. Idempotent: same env → same `config.yaml`.

`docker/hermes/entrypoint.sh` calls the patcher **after** `source agent.env` and **before** the
Hermes start — on **every** (re)start of the `hermes-worker` tmux session. This makes
the reload path trivial: rewrite `agent.env` + restart the session = new model live, no
separate config sync code needed.

### 3. Provisioning dispatch (`routers/agents.py`)

The hard `if runtime.runtime_type == "hermes"` branch is replaced by a registry lookup:

```python
adapter = get_adapter(harness)
if adapter is None:
    raise HTTPException(400, ...)          # unknown harness
if not is_compatible(harness, runtime):
    raise HTTPException(422, ...)          # protocol mismatch (e.g. anthropic runtime for hermes)
```

`is_compatible()`/`incompat_reason()` (from `harness_compat.py`, ADR-056) now also run at the
host provisioning entry point, not only on the cli-bridge switch — an openai↔anthropic mismatch fails
with a clear 422 message instead of silently starting wrong.

### 4. Auto-forward for host agents (`runtime_propagation.py`)

`mark_agents_for_sync()` now also flags host agents with a registered adapter
(`agent.agent_runtime == "host" and get_adapter(agent.harness or derive_harness(runtime))`), no longer
only cli-bridge. The sync pass branches: idle host agents get `adapter.build_agent_env()` (via
`sync_host_agent_model`) + `adapter.reload()` instead of `sync_docker_agent_files()` + `docker restart`.
Busy agents (`current_task_id` set) stay `pending_runtime_sync=true` and are retried by the next
watcher tick — no task aborted midway, same pattern as the cli-bridge path
(ADR-054). A manual **"Host-Agent neu laden" button** in the frontend (German UI label; "reload host agent") triggers the same host sync path
immediately.

### 5. `single_instance` clarification — amendment to ADR-029

ADR-029 introduced `runtimes.single_instance` with the intention "no second instance against the same
`~/.hermes/state.db`" — but what was implemented was a **blanket** switch block: every
binding change to or from a `single_instance` runtime threw `AgentNotSwitchableError (422)`,
even the mere rebinding of the **same** agent.

**Clarification:** `single_instance` means "no **parallel** instance", not "no rebinding".
A new helper `_is_host_inplace(agent)` (`agent_runtime_switch.py`) recognizes host agents
with a registered adapter and routes them to an **in-place switch**:

```
switch(agent=hermes, new_runtime)
  ├─ Guard: is_compatible(agent.harness, new_runtime)?         # else 422
  ├─ Guard: adapter present?                                    # else 422
  ├─ Redis lock mc:agent:{id}:runtime-switch (TTL 120s)
  ├─ In-progress check: agent busy? → 409 (without force)
  ├─ agent.runtime_id = new_runtime.id → commit
  ├─ adapter.build_agent_env() via sync_host_agent_model() → agent.env rewritten
  ├─ adapter.reload()  # kill → re-source agent.env → re-patch config.yaml → restart
  └─ Fail → full rollback (runtime_id + agent.env) + agent.runtime_switch_failed event
```

The flow is **strictly sequential** — kill the old session, then start anew — at no
point does a second Hermes process exist against the same state DB. This keeps the ADR-029
intention intact, without loosening the generic case (someone tries to bind a **second** agent to the same
`single_instance` runtime — parallelism): that case stays a hard 422.
`agent_runtime_switch.py` therefore checks `single_instance` only **if `not is_host_inplace`**.

**ollama-cloud as a regular runtime:** registered as `runtime_type: cloud` (openai-compatible,
`endpoint: https://ollama.com/v1`, `model_identifier: kimi-k2.6`), i.e. a normal
protocol-compatible switch target for Hermes — switching Spark ↔ ollama-cloud runs through the same
in-place path.

### 6. No LiteLLM / protocol shim

The adapter translates nothing between protocols. `protocol: "openai" | "anthropic"` is checked against the runtime via
`harness_compat.is_compatible()` (ADR-056) — a harness is only offered
runtimes of its own protocol. An anthropic `/v1/messages` shim for local
OpenAI models would remain (as noted in ADR-056 §v2) explicitly outside this round:
local OpenAI models run via the OpenAI-native harnesses (Hermes/omp), not via a translated
Claude Code path.

### 7. `ClaudeCodeHostAdapter` — designed, not implemented

`get_adapter("claude")` deliberately returns `None`. The extension point is documented (not
built): `build_agent_env` would render `ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_MODEL` from the
runtime binding (no inject for cloud OAuth runtimes — the OAuth keychain stays), `reload` would
use `launchctl kickstart -k gui/<uid>/<label>`, `protocol = "anthropic"`. **Boss stays completely
untouched in this round** — `docker/boss-host/start-claude.sh` (hardcoded
`ANTHROPIC_MODEL`, pure OAuth) is not part of this change. The adapter only comes into existence when
someone wants to opt in to binding a host `claude` agent to a custom runtime.

## Alternatives

- **Per-host-CLI hardcode branches** (extend `if runtime.runtime_type == "hermes": ...` everywhere).
  Rejected — exactly the pattern that already existed before this change and that would have made every future
  host integration (Claude Code with a custom endpoint) a Hermes bridge change with
  the corresponding blast radius.
- **LiteLLM/protocol shim so that every harness can speak every model.** Rejected for v1 —
  the harness is chosen for the protocol, not translated; a shim is additional infrastructure
  (own process, source of errors, latency) for a case that does not exist today (no user
  currently demands Claude Code against a local OpenAI model).
  Deliberately noted as a standalone, first-class runtime for later, not bolted on.
- **Loosen/remove `single_instance` in general.** Rejected — the original
  parallel-instance protection from ADR-029 is still needed (two Hermes processes against the same
  `state.db` corrupt state); the clarification only narrows the boolean to its actual purpose
  instead of removing it.
- **Host pull instead of backend push for the reload.** The bridge periodically polls a sync flag and
  restarts itself. Rejected (noted as open in the design doc, but decided) — push via
  `_ssh_host` → bridge `/restart` is symmetric to the existing cli-bridge propagation path
  (ADR-054) and needs no new polling interval.

## Consequences

### Positive

- **Generic pattern.** The next host harness (Claude Code with a custom endpoint, or a
  third CLI) gets an adapter instead of a new hardcode branch in three different
  files.
- **Hermes now actually follows the bound runtime** — model changes on Spark reach
  Hermes automatically (watcher tick, ≤90s) instead of being stuck on `ollama-cloud` forever.
- **Bidirectional switch.** Hermes can be switched at any time between compatible runtimes
  (Spark ↔ ollama-cloud ↔ any other openai-compatible runtime), without violating the
  single-instance guarantee.
- **`single_instance` means again what it should say** — no collateral damage for the
  in-place case, the actual parallel-instance protection stays hard.
- **No new infrastructure building block.** No LiteLLM process, no additional proxy — a pure
  backend service layer + a config patch script that already existed anyway.

### Negative

- **The adapter registry is still small (1 entry).** The generic pattern has so far only been verified on one
  case (Hermes) — whether the interface really suffices for a second, structurally different host harness
  (e.g. with its own approval flow) will only show with the next adapter.
- **`ClaudeCodeHostAdapter` is pure documentation.** No code, no test — the design assumptions
  (OAuth keychain exception, `launchctl kickstart` reload) are unverified until the actual
  implementation.
- **Two config sources for Hermes continue to exist side by side** (`agent.env` for MC-internal
  purposes + `~/.hermes/config.yaml` for the binary). The patch step is an additional
  translation hop that could be removed again with a hypothetical Hermes redesign (native `OPENAI_*`
  support).
- **No new LiteLLM shim still means: no cross-protocol switch.** Whoever wants to run Claude Code against a
  local OpenAI model has no way there even after this change — deliberately
  out of scope, but a known limit.

## Implementation

- `backend/app/services/host_harness_adapter.py` — NEW: `HostHarnessAdapter` protocol, `HermesAdapter`,
  `HOST_ADAPTERS` registry, `get_adapter()`, `sync_host_agent_model()`.
- `backend/app/routers/agents.py` (~1489) — provisioning dispatch: `get_adapter(harness)` +
  `is_compatible()` gate instead of the `if runtime.runtime_type == "hermes"` branch (400 unknown / 422
  incompatible).
- `backend/app/services/runtime_propagation.py` — `mark_agents_for_sync` flags host agents with an
  adapter (line ~58–65); the `_sync_one` equivalent branches host (`sync_host_agent_model` +
  `adapter.reload()`) vs. cli-bridge (line ~112–131).
- `backend/app/services/agent_runtime_switch.py` — `_is_host_inplace(agent)` (line ~299–310); host
  in-place switch branch (line ~524–595); `single_instance` checks now `if not is_host_inplace`
  (line ~425–449).
- `scripts/hermes-config-patch.py` — `_model_patches_from_env()`: `model.provider/base_url/default`
  from `OPENAI_BASE_URL`/`OPENAI_MODEL`, guard on missing vars, idempotent.
- `docker/hermes/entrypoint.sh` — calls the patcher after `source agent.env` and before the Hermes start,
  on every (re)start.
- `backend/config/runtimes.json` — `ollama-cloud` entry (`runtime_type: cloud`, openai-compatible)
  as a regular switch target.
- `frontend-v2/src/components/shared/RuntimeSwitchModal.tsx` + `frontend-v2/src/app/agents/[id]/page.tsx`
  + `frontend-v2/src/app/agents/page.tsx` + `frontend-v2/src/lib/types.ts` — runtime picker + reload button
  for host agents with an adapter; `RuntimeSwitchModal` shows an in-place hint instead of a hard lock.
- Commits: `7f5127fd`..`7b669f4f` on `feat/host-harness-adapter`.

## Related ADRs

- **ADR-029** (Hermes as host-side tmux worker) — amendment: `single_instance` means "no
  parallel instance", not "no rebinding"; the in-place switch is the safe form of
  rebinding added here.
- **ADR-054** (Runtime Watcher — model-drift auto-detection) — the auto-forward mechanism that
  host agents now inherit (`mark_agents_for_sync`/propagation tick, circuit-breaker pattern).
- **ADR-056** (Harness/Provider decoupling) — `harness_compat.is_compatible()`/`incompat_reason()`,
  which this change extends to the host provisioning entry point and the in-place switch;
  the adapter's `protocol` field mirrors the compat matrix there.
- **ADR-048** (Host Registry) — orthogonal: the physical machine on which a runtime runs
  (`hosts` table) stays unchanged; this ADR concerns the host-**agent** ↔ runtime binding, not
  runtime ↔ physical host.
- **ADR-045/049** (omp runtime, native TUI) — model for "MC follows the engine automatically" on a
  different harness; Hermes gets the equivalent pattern here for the host case.
