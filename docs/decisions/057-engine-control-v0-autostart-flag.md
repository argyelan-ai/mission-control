# ADR-057 — Engine Control v0: Autostart Flag via SSH

**Status:** Accepted
**Date:** 2026-07-05
**Scope:** Backend/Runtime | Backend/DB | Frontend/Runtimes | Infra/Runtime

_Translated from German 2026-12; content unchanged._

## Context

Runtime Management v1 (ADR-054) makes MC a pure observer of the inference
engine ("the engine leads, MC follows"): the watcher probes the active model every
90s, but MC cannot control anything about the engine's boot/lifecycle behavior
itself. The only exception so far: Wake-on-LAN for `power_managed` hosts
(ADR-042), which only wakes the box and does not configure the engine itself.

A concrete need: on the DGX Spark, a systemd unit decides at boot, based on a
flag file (`~/scripts/vllm-autostart.enabled`), whether vLLM starts up
automatically or not — e.g. to deliberately start manually after a restart
(recipe change, debugging) instead of the old state coming straight back up.
So far this could only be controlled via manual SSH, with no visibility in the
cockpit.

The host-registry rework (ADR-048) has already established a generic `hosts` table
with SSH credentials (`ssh_host`/`ssh_user`/`ssh_key_path`) + a resolver
(`host_resolver.resolve_host_for_runtime()`) — every runtime already knows its
host via `host_id`, without credentials having to be duplicated.

## Decision

Two new columns on `runtimes` (migration `0146_runtime_autostart`):
`autostart_supported` (bool, default false) and `autostart_flag_path`
(nullable string) — the absolute path of the flag file on the bound host.
Both are set by the operator at runtime (`PATCH /runtimes/db/{slug}`
or the UI), never seeded — the public-repo principle "no real hosts/
paths in the code" is preserved.

New service `services/runtime_autostart.py` runs `test -f` (status) and
`touch`/`rm -f` (toggle) via the existing `runtime_manager._ssh_run()`
— **no second SSH implementation**, but the same asyncssh path
as every other lifecycle command (docker start/stop, lms load, tmux). The
host comes via the existing resolver (`host_id` → `hosts` registry); there
is no additional `engine_control` JSON with its own host/user — that
would have been a second, competing source for credentials.

API: `GET /api/v1/runtimes/db/{slug}/autostart` (on-demand live probe, not
part of the 90s watcher cycle — SSH on every tick fleet-wide would be unnecessary
load) and `POST .../autostart {"enabled": bool}` (touch/rm + read-back
verification + `runtime.autostart_changed` activity event). An
unreachable host returns `enabled: null, reachable: false` or, on POST,
a 502 with a clear German-language error message — never a stack trace.

Frontend: `AutostartToggle` component on the `/runtimes` card (only if
`autostart_supported=true`), 3 states (on/off/unknown), disabled for an
unknown host, no optimistic UI — the toggle shows the new state only after
backend verification.

## Alternatives

- **New `engine_control` JSON field with its own host/user/flag_path**
  (original assignment): would have duplicated the host registry (ADR-048) —
  two sources for "where does this run", one via `host_id`, one embedded in the
  JSON. → Rejected in favor of the existing registry; only `flag_path`
  stays runtime-specific (the host itself is long modeled).
- **Periodic polling in the Runtime Watcher** (analogous to model probing,
  ADR-054): would have put SSH load on every tick, even if nobody
  is looking at the page. → Rejected (D-22 precedent: periodic probing
  deliberately avoided where on-demand is enough).
- **Own SSH library/connection for engine control**: would have duplicated the
  timeout/error-handling semantics of `_ssh_run`. → Rejected,
  `_ssh_run` reused.

## Consequences

### Positive
- First concrete building block of Cockpit v2 (engine control instead of mere
  observation) — a purely additive migration, no existing behavior
  affected (`autostart_supported` default false).
- No new credentials source: host resolution, SSH timeout and
  error semantics are 1:1 those of the existing lifecycle ops.
- Honest UI state: "unknown" instead of a false "off" for a dead
  host.

### Negative
- The live status is a separate on-demand call (no Redis cache like the
  90s watcher) — with very many simultaneous `/runtimes` viewers,
  several parallel SSH connections per card result. Currently not a
  problem (single-operator deployment), would have to be cached with multi-user scaling.
- `autostart_flag_path` is restricted to a character set + absolute path
  (regex) and is additionally `shlex.quote`-escaped — anyone who wants to autostart-control a file
  with more exotic characters in the path has to rename it.
- Cockpit v2 (full engine control: start/stop policies, recipe presets)
  deliberately stays parked — this ADR covers only the first, narrow case.

## References

- Affected files: `backend/app/models/runtime.py`,
  `backend/app/services/runtime_autostart.py`,
  `backend/app/routers/runtimes.py`,
  `backend/alembic/versions/0146_runtime_autostart.py`,
  `frontend-v2/src/app/runtimes/AutostartToggle.tsx`,
  `frontend-v2/src/lib/types.ts`, `frontend-v2/src/lib/api.ts`
- Related ADRs: ADR-048 (host registry — source of the SSH credentials),
  ADR-054 (Runtime Watcher — on-demand-vs-cycle precedent),
  ADR-042 (flask_wol/Wake-on-LAN — the only engine-control case so far)
