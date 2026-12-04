# ADR-042 — unsloth_porsche: power-managed runtime (PORSCHE) + Wake-on-LAN + runtime-readiness dispatch gate

**Status:** Accepted
**Date:** 2026-06-24
**Scope:** Infra/Runtime · Backend/Runtime · Backend/Dispatch · Backend/DB

_Translated from German 2026-12; content unchanged._

> **Note 2026-10-17:** the runtime_type value `unsloth_porsche` is now
> `flask_wol` (same word as the host kind, ADR-048); migration
> `0217_runtime_type_flask_wol` rewrites existing rows, slug and names stay.
> Settings `PORSCHE_*` are now `WOL_LAN_IP`, `WOL_MAC`, `WOL_BROADCAST`,
> `WOL_CONTROL_URL` (fallbacks only — the runtime/host row wins). The
> decision itself is unchanged.
>
> **Note 2026-10-19:** point 6 (gate only for `power_managed`) is extended by
> [ADR-097](097-delivered-is-not-working.md): the poll claim also waits for
> every local runtime whose models endpoint does not answer. Push sites stay
> as described here.

## Context

PORSCHE is a **Windows box** (LAN `192.0.2.20`, Tailscale `<tailscale-ip>`,
MAC `00:11:22:33:44:55`) that runs a local **unsloth OpenAI server**.
It is meant to become usable as an LLM runtime in Mission Control — so that existing
cli-bridge/host agents bind to it via `agent.runtime_id`, **exactly as they do today
with the DGX Spark runtimes** (vLLM/LMStudio/unsloth).

Two properties make PORSCHE fundamentally different from all previous runtimes:

1. **Different control plane.** The existing `unsloth` type runs on the DGX Spark
   (Linux `192.0.2.10`) and is controlled via **SSH + tmux** (`_ssh_run`). PORSCHE
   is Windows and is controlled via a **Flask server on `:5555`** (`POST /powershell`,
   `GET /health`) — no SSH, no tmux. Health runs via the
   OpenAI probe `/v1/models` instead of `/api/health`.
2. **Power-managed.** The box **sleeps when idle** and must be woken via
   **Wake-on-LAN** before use. All other runtimes run continuously.

This creates a practical problem for dispatch: an agent keeps running as a
24/7 process on the Mac Mini (container/host), only its **LLM brain (inference)**
sits on PORSCHE. If a task is injected into its session while the box is asleep,
the dispatch goes nowhere. MC is already **pull-based** (the agent polls
`/agent/me/poll`) — that opens a clean way to *park* the task until the brain is
online.

In addition, the backend (Docker container) cannot send a Wake-on-LAN magic packet
itself: WoL is an L2 broadcast and usually does not leave the container network stack.

Full analysis: `docs/plans/2026-06-24-porsche-unsloth-runtime-design.md`.

## Decision

A **new `runtime_type` `unsloth_porsche`** with its own lifecycle branch, a
host helper for Wake-on-LAN and a **fail-open runtime-readiness gate** in
dispatch that affects **exclusively power-managed runtimes**.

Concretely implemented (already committed on `feat/porsche-unsloth-runtime`):

1. **Own runtime type instead of extending the DGX branch.** `get_runtime_state`,
   `start_runtime`, `stop_runtime`, `restart_runtime` in
   `services/runtime_manager.py` each get their own
   `if runtime_type == "unsloth_porsche":` block. The existing `unsloth` path
   (SSH/tmux, DGX) stays **untouched** → zero DGX regression risk.

2. **Control via Flask `:5555` + PowerShell.** New helpers
   `_porsche_reachable(control_url)` (TCP/HTTP check `GET /health` — is the box awake?) and
   `_porsche_powershell(control_url, command, timeout)` (`POST /powershell`, returns
   `(stdout, stderr, returncode)` analogous to `_ssh_run`). Start uses the
   `runtime.launch_command` field (PowerShell command that starts the unsloth OpenAI
   server); stop kills the process on the OpenAI port on a best-effort basis
   (`_porsche_default_stop_command`, frees VRAM).

3. **New, nullable runtime fields.** On the `Runtime` model + `RuntimeCreate`/
   `RuntimeUpdate` + `to_registry_dict`: `control_url` (Flask `:5555` URL),
   `wol_mac_address` (target MAC) and `power_managed` (bool, default `false`,
   `server_default text("false")`). Migration **0130** adds the three columns;
   all existing runtimes keep NULL/false → unchanged behavior. The
   `unsloth-porsche` seed row comes idempotently from `backend/config/runtimes.json`
   via `runtime_seeder` and is **`enabled=false`** until the real PORSCHE values
   (OpenAI port, model name, `launch_command`) are entered.

4. **Demand-driven lifecycle.** WoL only wakes the box (cheap, no model).
   The model is loaded **on demand** into VRAM via start (warmup ~1–3 min). So
   GPU/VRAM/power run only when inference actually happens — no autostart.
   State mapping (from `get_runtime_state`, field `state` + debug field
   `container_status`):
   - `:5555` not reachable → `state="stopped"`, `container_status="asleep"`
   - `:5555` up, `/v1/models` ≠ 200 → `state="stopped"`, `container_status="booted_no_model"`
   - `:5555` up, `/v1/models` = 200 → `state="ready"`, `container_status="serving"`

5. **Wake-on-LAN via host helper.** New endpoint
   `POST /api/v1/runtimes/{id}/wake` → `runtime_manager.wake_runtime(rt)`. Since the
   backend cannot send an L2 broadcast, it **writes a trigger file** to
   `settings.wake_request_dir` (= `~/.mc/wake-requests/<slug>.request.json`, under
   the existing `~/.mc` bind mount, the same absolute path in Docker via `HOME_HOST`).
   Shape: `{slug, mac, ip, broadcast, requested_at}`. A host-side
   launchd watcher on the Mac reads the file and calls the existing
   `~/.claude/skills/wake-porsche/wake_porsche.py`
   (`--mac --ip --broadcast --wait`), which sends the magic packet.
   `wake_runtime` is hard-gated on `power_managed` (400 otherwise), 404 if the
   runtime is missing.

6. **Runtime-readiness dispatch gate (fail-open, power-managed only).** New service
   `services/runtime_readiness.py` with `runtime_ready_for_agent(agent, session)
   → (allowed, reason)`. Consulted at **both** dispatch entry points:
   - `operations.check_dispatch_allowed` (step "3.5", new optional
     `session` parameter; all 6 push-dispatch call sites — 5 files,
     `task_lifecycle.py` with two — pass `session`).
   - `routers/agents.py::agent_poll` (poll-pull claim path, only the fresh
     inbox task is gated; recovery and phase_approval claims stay
     untouched).

   **Iron guardrail:** The gate returns **`(True, None)` immediately** if
   (a) the kill switch `settings.enable_runtime_readiness_gate` is off, (b)
   `agent.runtime_id` is NULL, or (c) the bound runtime is not `power_managed`.
   So **every other agent** (24/7 cli-bridge, host Boss/Hermes/Jarvis,
   DGX vLLM/LMStudio/unsloth, cloud) runs the **unchanged** path. Readiness is briefly cached
   in Redis (`settings.runtime_readiness_cache_ttl`, 15 s) so that the
   5 s poll loop does not hammer `:5555`. **Every unexpected error falls OPEN**
   (allows dispatch) — a gate bug can never leave the fleet stalled.

7. **Manual wake by default.** Auto-wake-on-dispatch is deliberately **not** built
   (see Alternatives) — the default is: Mark clicks "Wake", the box boots, start
   loads the model, and at `ready` the already parked task is pulled into the session
   automatically on the next poll.

8. **Runtime writes are admin-only.** `launch_command` and `control_url` flow into
   a PowerShell execution and an outgoing backend POST respectively. The writing
   DB CRUD endpoints (`POST/PATCH/DELETE /runtimes/db…`) are therefore raised to
   `require_role(Role.ADMIN)` (previously `require_user`, which also admitted viewers)
   — analogous to the secrets table (ADR-033). `control_url` is additionally validated
   (must be `http(s)://`). This closes the RCE/SSRF vector "viewer sets
   `launch_command` → start executes it on PORSCHE".

## Alternatives

- **Extend the existing DGX `unsloth` branch (instead of a new type).** → Rejected.
  The `unsloth` path is hard-wired to `_ssh_run`/tmux/`/api/health`; bending it
  to PORSCHE's Flask `:5555`/PowerShell/`/v1/models` would break the DGX path
  or riddle it with special cases. Own type = minimal intervention,
  zero regression risk.

- **Backend sends WoL directly (host network / privileged container).** →
  Rejected. L2 broadcast from the Docker network stack is unreliable and would require a
  host-network or privileged hack. The trigger-file route uses the
  existing `~/.mc` bind mount (which agents already run through today), needs
  no new service and is cleanly testable.

- **Auto-wake-on-dispatch (assignment wakes the box automatically).** → Deferred
  for now, as a later opt-in stage (flag `auto_wake` per runtime,
  default off). The default is manual waking — power/taste stay in Mark's hands,
  and an accidentally assigned task should not boot a sleeping box unasked.

- **Periodic background readiness probing.** → Rejected (consistent with D-22 /
  ADR-028). It would put permanent load on `:5555` and could keep the box awake.
  Instead it probes only when a task is actually waiting for the agent, and
  the result is briefly cached in Redis.

## Consequences

### Positive
- PORSCHE becomes a full LLM runtime — agents bind via `runtime_id`
  as they do to the DGX, without the agent itself moving.
- **Zero DGX regression risk**: own type/branch, existing `unsloth` paths
  untouched; all new DB fields nullable/default-off.
- **Power/VRAM only on demand**: WoL is cheap, the model loads only on demand.
- **The 24/7 fleet is structurally protected**: the gate only applies to
  agents bound to power-managed runtimes, with early return + kill switch + fail-open.
- Tasks never go nowhere: a task for a sleeping PORSCHE stays parked
  (inbox, `dispatched_at` unset) until the brain is `ready`.

### Negative / watch out
- **The dispatch change remains high-risk.** `check_dispatch_allowed` and `agent_poll`
  are hot paths (impact table in CLAUDE.md). Mitigation is built in (early
  return, fail-open, kill switch, cache) + regression tests
  (`tests/test_runtime_readiness_gate.py`), but every future change to the gate must
  prove that non-power-managed agents stay behaviorally identical.
- **New moving part: the host-side launchd watcher.** Backend and watcher
  communicate only via trigger files; if the watcher fails, nothing happens on
  "Wake" (the backend still reports `ok`, because it only writes the file).
  Watcher health is an operational responsibility.
- **Placeholder values.** The seed is `enabled=false`; `endpoint`, `model_identifier`
  and `launch_command` are TODO placeholders until the real PORSCHE values are known.
  `start_runtime` refuses to start as long as `launch_command` begins with `TODO`.
- **DHCP risk.** `192.0.2.20` may change → DHCP reservation or mDNS fallback
  recommended (open operational item).
- The model warmup (1–3 min after start) briefly reads as `booted_no_model` until
  `/v1/models` answers — accepted for v1; the start message points this out.

### Security

- **Command execution is intended** (`launch_command` → PowerShell on PORSCHE). Control
  therefore lies in authorization: runtime writes are admin-only
  (point 8), `control_url` is validated as `http(s)://`. This way no
  low-privilege MC account can open an RCE/SSRF vector.
- **Open operational item (PORSCHE side, not in this repo):** According to the runbook, the Flask `:5555`
  server has **no authentication of its own** and is reachable on the LAN.
  Anyone in `192.0.2.0/24` could execute PowerShell there — independent
  of MC. **Recommendation:** restrict `:5555` to the Mac Mini via firewall **or**
  introduce a shared secret/token between backend and `:5555`. Until then, the
  LAN/Tailscale restriction (single-operator setup) is the only barrier.
- **Observability:** Write failures of the wake trigger and a down watcher are
  currently visible only as 400/log (see Negative) — as a follow-up an ops event +
  deploy assertion (`wake_request_dir` == watcher `WatchPaths`).

## References

- Affected files:
  - `backend/app/models/runtime.py` — `control_url`, `wol_mac_address`, `power_managed` + `to_registry_dict`
  - `backend/alembic/versions/0130_runtime_power_managed.py` — migration (3 columns)
  - `backend/app/services/runtime_manager.py` — `_porsche_reachable`, `_porsche_powershell`, `_porsche_default_stop_command`, `unsloth_porsche` branches in `get_runtime_state`/`start_runtime`/`stop_runtime`/`restart_runtime`, `wake_runtime`
  - `backend/app/services/runtime_readiness.py` — `runtime_ready_for_agent` / `is_runtime_ready` / `_probe_ready`
  - `backend/app/services/operations.py` — `check_dispatch_allowed` step 3.5 (`session` param)
  - `backend/app/routers/agents.py` — `agent_poll` readiness gate (fresh inbox task)
  - `backend/app/routers/runtimes.py` — `POST /{runtime_id}/wake` + `RuntimeCreate`/`RuntimeUpdate` fields
  - `backend/app/services/runtime_seeder.py` — seeds `control_url`/`wol_mac_address`/`power_managed`/`launch_command`
  - `backend/config/runtimes.json` — `unsloth-porsche` seed (`enabled=false`)
  - `backend/app/config.py` — `porsche_lan_ip`/`porsche_mac`/`porsche_broadcast`/`porsche_control_url`/`wake_request_dir`/`enable_runtime_readiness_gate`/`runtime_readiness_cache_ttl`
  - `~/.claude/skills/wake-porsche/wake_porsche.py` — host-side WoL script
- Tests: `backend/tests/test_runtime_manager_porsche.py`, `backend/tests/test_runtime_readiness_gate.py`
- Design doc: `docs/plans/2026-06-24-porsche-unsloth-runtime-design.md`
- Related ADRs: ADR-017 (runtime registry in DB), ADR-028 (runtime registry DB-only + background probing rejected), ADR-027 (agent↔runtime binding), ADR-029 (Hermes — single_instance non-switchable pattern), ADR-036 (runtime `launch_command`)
