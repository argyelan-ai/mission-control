# ADR-036 — Runtime `launch_command` for recipe-launched containers

**Status:** Accepted
**Date:** 2026-05-15
**Scope:** Backend/Runtime, Infra/Runtime
**Extends:** ADR-028 (Runtime Registry DB-only)

_Translated from German 2026-12; content unchanged._

## Context

ADR-028 (Phase 16) made the runtime registry DB-only: the `runtimes`
table is the source of truth, `runtime_manager.start_runtime(rt)` simply does
`docker start <container_name>` via SSH for `vllm_docker` runtimes.

The model failed again on 2026-05-16: the operator stopped the qwen-vllm container
`sparkrun_1299888bb0f6_solo` via the `/runtimes` UI. `docker stop`
with sparkrun's `--rm` default removed the container completely instead of
just stopping it. The follow-up click on "Start" called
`docker start sparkrun_1299888bb0f6_solo` on a container that no longer
existed — `Error: No such container`.

The problem is not specific to sparkrun: every recipe-based
launcher (k3s pods, systemd units with auto-cleanup, ephemeral LM Studio
workloads) does something similar. The ADR-028 assumption "a container name
permanently identifies the same container" does not hold.

## Decision

New nullable field `runtimes.launch_command` (TEXT) as a recipe-aware
re-launch path. `start_runtime()` for `vllm_docker` decides at
call time:

```
Path A: docker inspect --format '{{.State.Status}}' <container_name>
        → container exists  → docker start <container_name>
Path B: container not there     → SSH `bash -lc <launch_command>` (detached
                                  via nohup, logs to
                                  ~/.cache/mc/runtime-launch-<slug>.log)
Path C: container not there +
        no launch_command   → clear error message
```

Path B uses `shlex.quote()` so that a UI-pasted launch_command with `;` or
`$(…)` is passed as **one** argument to `bash -lc` and is not expanded by the SSH host
shell.

The recipe is responsible for **labeling** the resulting container
(e.g. `--label mc.runtime.slug=qwen-general`), so that future
`stop_runtime()` / `restart_runtime()` calls can still find the container by
label — whether the recipe assigns a deterministic name
(sparkrun's hash-based `sparkrun_<hash>_solo`) or a fresh one
is then opaque to MC.

Migration `0117_runtime_launch_command.py` creates the column (nullable).
Migration `0118_seed_qwen_general_launch_command.py` seeds qwen-general
with the live-verified sparkrun call:

```
uvx sparkrun run @official/qwen3.6-35b-a3b-fp8-vllm
  --solo --no-rm --ensure --no-follow
  --label mc.runtime.slug=qwen-general
```

Idempotent (`WHERE launch_command IS NULL`), so that hand edits are not
overwritten later.

## Alternatives

- **Container name as a stable label-based identifier** (`docker ps -q
  --filter label=mc.runtime.slug=…`) instead of the `container_name` column →
  Rejected for now (too invasive a refactor: stop/restart/health/probe
  would all have to be switched in parallel, plus the frontend UI still edits
  `container_name`). Possible as Phase 2 once the launch path
  has proven itself.
- **Recipe column instead of `launch_command`** with a backend-side template
  ("for sparkrun: `uvx sparkrun run @<recipe> --solo …`") → Rejected
  because that makes MC a wrapper for sparkrun. `launch_command` as a
  free shell line stays vendor-agnostic.
- **Auto-recreate from the image tag** (`docker run --rm <runtime.image>`) →
  Rejected because sparkrun starts the container with lots of args
  (model, gpu-mem, kv-cache, etc.) that we cannot derive from the image tag.
- **The backend drives sparkrun's CLI** (`subprocess.Popen(["uvx",
  "sparkrun", …])`) → Rejected because `sparkrun` runs on the DGX Spark,
  not in the backend container — SSH is mandatory.

## Consequences

### Positive

- `/runtimes` start works again, even after a `--rm`-induced cleanup
  (two clicks: stop → start, no manual SSH intervention needed).
- Vendor-agnostic: the same path works for sparkrun, k3s
  apply commands, systemd unit start, custom bash scripts.
- Idempotency on two levels: `--ensure` in the sparkrun call makes the
  launch idempotent, `WHERE launch_command IS NULL` in the seed migration
  protects manual edits.
- `shlex.quote()` also rules out shell injection if the operator enters a
  launch command with `&&` or `;`.

### Negative

- `container_name` and `launch_command` must be kept consistent:
  if the recipe produces a different container name than in the DB,
  Path A comes up empty on the next start and Path B runs → possibly two
  containers in parallel. Not a problem today (the sparkrun hash is
  deterministic), but a later recipe change could break that.
- `stop_runtime()` and `restart_runtime()` still use `container_name`
  — if Path B produced a fresh name, the DB is stale. Migration
  to label-based stop is marked as Phase 2, but deliberately NOT in
  this commit.
- The frontend RuntimeEditor does not show the field yet — operator edits must
  go via `PATCH /api/v1/runtimes/{id}` or similar directly against the API.
  A separate frontend phase is pending.
- `nohup … &` runs detached: the backend gets no feedback from the subsequent
  boot process. State is pulled via `health` / probe URL,
  not pushed.

## References

- Affected files:
  - `backend/app/models/runtime.py:34-43` (`launch_command` field)
  - `backend/app/services/runtime_manager.py:420-475` (`start_runtime`
    Path A/B/C)
  - `backend/app/routers/runtimes.py:60, 84` (RuntimeCreate/Update schemas)
  - `backend/alembic/versions/0117_runtime_launch_command.py`
  - `backend/alembic/versions/0118_seed_qwen_general_launch_command.py`
- Commits: `f3d24918` — feat(runtimes): launch_command fallback when
  container is gone, `932e4999` — chore(seed): qwen-general launch_command
- Related ADRs: ADR-028 (Runtime Registry DB-only), ADR-027 (Universal
  Agent Runtime Binding), ADR-013 (Settings.json Single SoT)
- Tests: `backend/tests/test_runtime_launch_command.py` (8 cases)
- Live-verified: 2026-05-16 12:00 UTC, qwen-general start → vllm
  HTTP 200 after 5 min build + 3 min warmup; researcher task "Wetter" (weather) ran
  in 82 s with qwen3.6 (44× faster than Nemotron, see
  `project_mc_runtime_glm51_fix_2026-05-15.md` memory).
