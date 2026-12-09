# ADR-048 — Host Registry Instead of a New runtime_type per Box

**Status:** Accepted
**Date:** 2026-07-02
**Scope:** Backend/Runtime · Backend/DB · Frontend/Runtimes · Infra/Runtime

_Translated from German 2026-12; content unchanged._

## Context

Since v0.1.0, MC is **public** (github.com/argyelan-ai/mission-control) — OSS users have
*different* GPU boxes than we do (or none at all). The control plane, however, assumed
"exactly one GPU box" everywhere:

1. **`_ssh_run` hard-wired to `settings.dgx_ssh_host`** — every SSH lifecycle operation
   (docker start/stop, lms load/unload, tmux, nvidia-smi, eviction) implicitly landed
   on the DGX Spark. `get_spark_metrics()` knew exactly one Spark, the IP `.154`
   was in ~40 files.
2. **Every new box = a new `runtime_type` + copy-paste control code.** PORSCHE got
   `unsloth_porsche` (ADR-042), Hermes its own type (ADR-029), omp likewise
   (ADR-045). The pattern does not scale to N boxes: the *lifecycle mechanism*
   (SSH vs. Flask-WoL vs. local) was confused with the *host*.

At the same time, the core flow for OSS users has to stay intact: a **fresh install without
a GPU host** (only Anthropic cloud runtimes) must work completely — 0 hosts
is not an error state.

Design spec: `docs/plans/2026-07-02-host-registry-design.md` (approved, option B).

## Decision

A **generic host registry**: new table `hosts` (migration `0133_host_registry`,
model `backend/app/models/host.py`) with `kind` = `ssh` | `flask_wol` | `local` plus
connection data (`ssh_host`/`ssh_user`/`ssh_key_path`, `control_url`,
`wol_mac_address`, `power_managed`). `runtimes` gets `host_id` (FK, nullable,
`ondelete=SET NULL`).

Resolution runs via `backend/app/services/host_resolver.py`:

```
resolve_host_for_runtime(session, runtime) -> ResolvedHost | None
  1. runtime.host_id        → host row (disabled → warning, no silent fallback)
  2. runtime.host (legacy)  → ad-hoc ResolvedHost + settings.dgx_ssh_*
  3. settings.dgx_ssh_host  → ad-hoc ResolvedHost (today's behavior)
  4. otherwise              → None (lifecycle ops: clear error; HTTP-only probes keep running)
```

`runtime_manager` now works only with `ResolvedHost` — never directly with
`settings.dgx_ssh_*` anymore. `_ssh_run` gets the host as a parameter, `get_spark_metrics()`
becomes `get_host_metrics(host)`, eviction is host-scoped. A bootstrap seed in the lifespan
(analogous to the runtime seed, ADR-028) seeds `dgx-spark`/`porsche` idempotently from env/existing data
and links existing runtimes by endpoint IP. API: `routers/hosts.py`
(CRUD admin-only, metrics, delete guard for bound runtimes) +
back-compat alias `GET /runtimes/spark/metrics`.

**ADR-042 stays valid:** the `flask_wol` mechanism (Flask `:5555`, Wake-on-LAN,
readiness gate) is unchanged — it is only moved from the runtime type to the host.
What is replaced is exclusively the pattern "new box = new runtime_type".

## Alternatives

- **Quick fix only** (`_ssh_run` just gets an optional host parameter, no
  table): Description — minimal decoupling without a data model. → Rejected because
  the host data would then stay scattered across settings/runtime fields/hardcodes;
  OSS users could not declare their own boxes, and the next box would again have
  produced copy-paste control code.
- **Full fleet + scheduler** (agent-container placement on remote hosts,
  VRAM scheduler, Kubernetes-like): Description — hosts not only as the
  LLM control plane, but as a general compute fleet. → Rejected because of **YAGNI**:
  no current need, a large jump in complexity. Deliberately parked as wave 3;
  agent containers stay on the MC host.

## Consequences

### Positive
- A new box = **one DB row** instead of a new runtime_type + copy-paste lifecycle branch.
- OSS-friendly: a fresh install without a GPU host runs error-free with 0 hosts
  (cloud runtimes need no host); own boxes can be declared via API/UI.
- `runtime_manager` is decoupled from `settings.dgx_ssh_*`; metrics + eviction
  generic per host instead of hard-wired to the Spark.
- Back-compat chain: existing installations behave byte-identically
  as long as only the settings fallback applies.

### Negative
- Legacy runtime fields (`host`, `control_url`, `wol_mac_address`, `power_managed`)
  stay as a **deprecated** fallback — two sources of truth until
  cleanup, the resolver chain has to stay documented.
- Four-stage resolution is more indirection than the old hardcode; misconfiguration
  (e.g. a disabled host) has to stay visible via warnings.
- Wave 3 (placement/scheduler) is deliberately parked — whoever needs it has to extend the
  registry then, instead of finding pre-built complexity here.

## References

- Affected files: `backend/app/models/host.py`, `backend/app/services/host_resolver.py`,
  `backend/app/services/runtime_manager.py`, `backend/app/routers/hosts.py`,
  `backend/alembic/versions/0133_host_registry.py`, `frontend-v2/src/lib/types.ts`,
  `frontend-v2/src/lib/api.ts` (hosts section of the `/runtimes` page)
- Design spec: `docs/plans/2026-07-02-host-registry-design.md`
- Related ADRs: ADR-042 (stays valid — flask_wol mechanism), ADR-028 (seed pattern),
  ADR-029, ADR-045 (examples of the superseded pattern), ADR-017 (registry in DB)
