# ADR-024 — Claude process recycling in the Docker agent container

**Status:** Accepted
**Date:** 2026-04-26
**Scope:** Infra/Runtime · Backend/Provisioning · Container Lifecycle
**Supersedes:** —
**Related:** ADR-013 (Docker V2 tmux layout), ADR-019 (Claude Fleet Hybrid), ADR-022 (~/.mc Home Layout)

_Translated from German 2026-12; content unchanged._

## Context

The phase 2 memory baseline (MEM-02, `.planning/notes/memory-baseline.md`) identified the
`claude` binary as the dominant 24h RAM growth source in the Docker agent fleet:
Σ +3380 MB across 8 mc-agent-* containers, peak 906 MB on
mc-agent-researcher. bun = 0 MB growth, node = 175 MB (≤5% of claude).
A container restart frequency would tear down running tasks → we need an
**intra-container** mechanism.

Phase 1 (REL-01..07) + phase 2 (MEM-02..05) created the prerequisites:
the ACK handshake survives container restart cases, Jinja cache
+ Qdrant index + intelligence interval pushed the other RAM consumers
to the floor — the remaining growth is clearly attributable to the `claude`
binary.

## Decision

A bash watchdog `recycler.sh` lives as tmux window 2 in the container. Loop every 60s:

- **Idle trigger:** mtime of `/home/agent/.claude/last-task.marker` (written by
  poll.sh after `heartbeat "working"`) ≥ 15 min →
  `tmux respawn-pane -t {session}:0 -k`.
- **Threshold trigger (safety net):** claude RSS > 1500 MB → respawn
  regardless of idle state.
- **Debounce:** minimum gap of 5 min between recycles.

**Window topology** (extends ADR-013):

- Window 0: `claude` (start-claude.sh loop) — recycle target
- Window 1: `poll.sh` (task polling) — UNTOUCHED
- Window 2: `recycler.sh` (NEW) — watchdog

**Two-tier kill switch** (mirrors MEM-05 phase 1 D-09..D-11):

- **Global:** `AGENT_RECYCLER_ENABLED` env var in
  `docker/docker-compose.agents.yml` (default: `true`).
- **Per agent:** `agents.recycler_enabled` (BOOL nullable). NULL = follow
  global; True/False = explicit per-agent override.

The backend renders the effective value on sync-config into `agent.env` AND as a
bootstrap token. The container reads it once at start, no runtime round trip.
The recycler script no-ops via `exec sleep infinity` when disabled.

## Alternatives

- **Automate container restart** (`docker restart` loop) → rejected.
  Tears down running tasks. ADR-022 + the phase 1 ACK handshake build container
  stability on the assumption that running tasks survive restarts — that holds for
  *individual* restarts, not 24x/day.
- **`tmux send-keys C-c C-c`** instead of `respawn-pane` → rejected. claude can
  ignore SIGINT mid-MCP-call or stall. `respawn-pane -k` SIGKILLs
  decisively — the only state lost is the in-memory session, exactly
  what should go. Verified live on mc-agent-rex (PID 39 → 99794,
  container stayed up, bash loop kept running).
- **Backend round trip instead of a marker file** → rejected. Couples the recycler to
  backend availability. If the backend is down, the recycler should
  keep running all the more.
- **Python script instead of bash** → rejected. A Python interpreter is ~30-40 MB
  resident per container. We are reducing RAM, not adding.
- **Sidecar Docker container for the watchdog** → rejected. Adds compose
  complexity, mount sharing for `/proc/{pid}/`, network for tmux RPC —
  no upside given the in-container model is trivial.
- **Adaptive RSS threshold** (auto-tune based on 7-day soak data) →
  deferred. Premature optimization; static 1500 MB threshold first, tune
  manually after the first soak.

## Consequences

### Positive

- Σ container RAM growth over the 7-day soak: 3380 MB → ≤ 700 MB (target).
- No task loss (window 1 poll.sh keeps running, window 0 starts empty
  and gets the next task via re-dispatch).
- The two-tier kill switch allows surgical disable per agent without redeploy.
- Reuse of existing infrastructure (tmux, pgrep, ps, stat) —
  no new container deps.
- Observability via `docker logs` (same channel as `[entrypoint]` and
  `[watchdog]` lines).

### Negative

- The idle 15 min window shifts cold start from ~200ms (warm process) to
  ~3-5s (fresh claude + SOUL.md reload). Acceptable — fits within the
  ACK timeout anyway (15 min for cli-bridge, ADR-018 / phase 1).
- Continuous recycle events add to the logs (low verbosity, ~1 line/h
  typical).
- Sparky (openclaude binary) is a recycler no-op via the `pgrep -x claude` exact match.
  Intended — Sparky has a different memory footprint and should be
  examined separately if needed.

## Soak validation

### Before (phase 2 baseline, 24h window until 2026-04-25 20:23 UTC)

Source: `.planning/notes/memory-baseline.md` (phase 2 MEM-02 verdict, generated
by `tools/per-process-snapshot.py` before recycler deployment).

- **Σ claude growth (24h restart-aware):** +3380 MB across 8 mc-agent-* containers
- **Σ claude peak:** 4050 MB
- **Peak RSS:** 906 MB on mc-agent-researcher
- **Σ bun growth:** +0 MB (no contribution)
- **Σ node growth:** +175 MB (~5% of claude — minor)

Per-container claude restart-aware growth (phase 2 baseline):

| Container | claude growth | claude peak |
|-----------|--------------:|------------:|
| mc-agent-davinci | +495 MB | 432 MB |
| mc-agent-deployer | +293 MB | 438 MB |
| mc-agent-freecode | +451 MB | 603 MB |
| mc-agent-researcher | +789 MB | 906 MB |
| mc-agent-rex | +601 MB | 415 MB |
| mc-agent-shakespeare | +297 MB | 426 MB |
| mc-agent-sparky | +86 MB | 411 MB |
| mc-agent-tester | +368 MB | 419 MB |
| **Σ** | **+3380 MB** | **4050 MB** |

### Day 1 (post-deploy, 2026-04-26 12:03 UTC, T+2h after recycler went live)

Source: `.planning/notes/memory-baseline-day1-postdeploy.md`. Note: at T+2h the
24h window still contains mostly pre-deploy data — this
snapshot serves as a **bridge measurement** (proof of recycler activity after
container recreate), not as a soak verdict. The real comparison point is
T+7d (see next section).

- **Σ claude growth (24h restart-aware):** +2207 MB across 7 mc-agent-* containers (tester missing — no CSV samples since recreate)
- **Σ claude peak:** 3137 MB
- **Peak RSS:** 436 MB on mc-agent-freecode (well below the 906 MB phase 2 peak)
- **Recycler activity since soak start (2026-04-26T11:50:04Z):**
  - 8/8 containers have the `[agent-recycler ...] starting` log line
  - mc-agent-rex: 1 recycle event (from the smoke test in plan 03-06)
  - 7/8 containers: 0 recycles so far (too early — the idle trigger needs ≥15 min idle, the RSS trigger needs >1500 MB)

### After (7-day soak, T+7d ≥ 2026-05-03T11:50:04Z)

`[TO BE POPULATED 2026-05-03+ — plan 03-07 tasks 4-6 fill this section with
post-soak Σ growth, recycle event count per container, and the final verdict line.]`

Plan 03-07 sign-off workflow:

1. Re-run `tools/per-process-snapshot.py` (overwrites
   `.planning/notes/memory-baseline.md` with T+7d data)
2. Compare the verdict section: phase 2 baseline (above) vs T+7d output
3. Per-container recycle event count via
   `docker logs --since 2026-04-26T11:50:04Z <container> | grep -c "agent-recycler.*recycled"`
4. The operator verifies the D-17 acceptance condition (a) OR (b)

### Success criterion (D-17)

Σ growth ≤ ±10% of baseline (3380 ± 338 MB) OR ≥3 containers with a flat
trend over the 7-day window. `tools/per-process-snapshot.py` overwrites
`.planning/notes/memory-baseline.md` — compare the verdict section before/after.

## Rollback

### Global kill switch (all 8 mc-agent-* containers)

**Background:** The compose definition uses `${AGENT_RECYCLER_ENABLED:-true}`
as the default — i.e. if the variable is NOT set in the shell environment or in an
`--env-file`, it is automatically set to `true`. For the
rollback it must be set explicitly to `false`.

Step 1: Set `AGENT_RECYCLER_ENABLED=false`. Three equivalent ways
(in order of recommendation):

```bash
# Option A (recommended, persistent): add a line to docker/.env.agents
echo "AGENT_RECYCLER_ENABLED=false" >> docker/.env.agents

# Option B (persistent, alternative): add a line to .env
echo "AGENT_RECYCLER_ENABLED=false" >> .env

# Option C (one-shot, not persistent): inline on the compose call
AGENT_RECYCLER_ENABLED=false docker compose ... up -d --force-recreate ...
```

Step 2: Force-recreate all agent containers with the canonical
multi-file compose invocation (caveat 2 from plan 03-05):

```bash
docker compose \
  -f docker-compose.yml \
  -f docker/docker-compose.agents.yml \
  --env-file .env \
  --env-file docker/.env.agents \
  up -d --force-recreate \
  mc-agent-rex mc-agent-freecode mc-agent-tester mc-agent-deployer \
  mc-agent-researcher mc-agent-shakespeare mc-agent-davinci mc-agent-sparky
```

Step 3: Verify that the recycler is in the disabled path:

```bash
# Per container: recycler logs a "disabled" line + is in sleep infinity
for c in $(docker ps --filter 'name=mc-agent-' --format '{{.Names}}'); do
  docker logs --tail 30 "$c" 2>&1 | grep -E "agent-recycler.*disabled" \
    && echo "$c: ✓ disabled"
done

# Per container: claude process keeps existing (only recycler.sh is a no-op)
for c in $(docker ps --filter 'name=mc-agent-' --format '{{.Names}}'); do
  pid=$(docker exec "$c" pgrep -x claude || echo "none")
  echo "$c: claude PID = $pid"
done
```

The recycler stops (jumps straight into `exec sleep infinity` on the next
container start). claude processes accumulate as before phase 3 — no
regression, just the status quo ante.

### Per-agent override (surgical, without redeploy)

```sql
-- Disable the recycler for a single agent:
UPDATE agents SET recycler_enabled = false WHERE name = 'rex';
```

```bash
# Backend sync-config re-renders agent.env (plan 03-04 env-render path);
# the next container start (or docker restart) reads the new value:
curl -s -X POST -H "Authorization: Bearer $ADMIN_JWT" \
  http://localhost:8000/api/v1/agents/$AGENT_ID/sync-config
docker compose -f docker/docker-compose.agents.yml restart mc-agent-rex
```

### Verification sequence (synthetic — does NOT stop the recycler)

A safety test of the rollback path without actually switching off the recycler
(e.g. during the soak window):

```bash
# 1. The compose file checks that all 8 services have AGENT_RECYCLER_ENABLED:
docker compose \
  -f docker-compose.yml \
  -f docker/docker-compose.agents.yml \
  --env-file .env \
  --env-file docker/.env.agents \
  config | grep -c "AGENT_RECYCLER_ENABLED"
# Expected: 8 (one line per mc-agent-* service)

# 2. The OS-level env var is visible in every container:
for c in $(docker ps --filter 'name=mc-agent-' --format '{{.Names}}'); do
  val=$(docker exec "$c" sh -c 'echo $AGENT_RECYCLER_ENABLED')
  echo "$c: AGENT_RECYCLER_ENABLED=$val"
done
# Expected: 8 lines with =true (while the recycler is active)

# 3. claude-config/.env has the written value (plan 03-04 env-render):
for c in $(docker ps --filter 'name=mc-agent-' --format '{{.Names}}'); do
  agent=${c#mc-agent-}
  if [ -f ~/.openclaw/agents/$agent/claude-config/.env ]; then
    val=$(grep AGENT_RECYCLER_ENABLED ~/.openclaw/agents/$agent/claude-config/.env || echo "missing")
    echo "$c: .env line = $val"
  fi
done
```

If all three checks are ✓, the env var path for the kill switch is
verified reachable — the rollback will work without having to
actually perform it.

## References

- **Key files (phase 3 implementation):**
  - `docker/mc-agent-base/recycler.sh` (NEW, plan 03-01 skeleton, plan 03-05 body)
  - `docker/mc-claude-agent/recycler.sh` (NEW, plan 03-01 skeleton, plan 03-05 body)
  - `backend/app/services/recycler_config.py:get_effective_recycler_enabled` (NEW, plan 03-02)
  - `backend/alembic/versions/0090_agent_recycler_enabled.py` (NEW, plan 03-03)
  - `backend/app/config.py:agent_recycler_enabled` (MOD, plan 03-02)
  - `backend/app/models/agent.py:recycler_enabled` (MOD, plan 03-03)
  - `backend/app/services/docker_agent_sync.py` (MOD, plan 03-04 — env line)
  - `backend/app/routers/internal.py:agent_bootstrap` (MOD, plan 03-04)
  - `docker/mc-agent-base/entrypoint.sh` (MOD, plan 03-05 — window 2 spawn)
  - `docker/mc-claude-agent/entrypoint.sh` (MOD, plan 03-05 — mirror)
  - `docker/mc-agent-base/poll.sh` (MOD, plan 03-05 — touch marker after heartbeat)
  - `docker/docker-compose.agents.yml` (MOD, plan 03-05 — env var on services)
- **Related ADRs:** ADR-013 (Docker V2 tmux), ADR-019 (Claude Fleet),
  ADR-022 (~/.mc layout)
- **Phase doc:** `.planning/phases/03-memory-leak-root-cause-fix/`
- **Data sources:**
  - `~/Library/Logs/openclaw-memlog/snapshots-*.csv` (sampler 5-min interval,
    8+ days of data as of 2026-04-26)
  - `tools/per-process-snapshot.py` (re-runnable, overwrites
    `.planning/notes/memory-baseline.md`)
- **CONTEXT decisions:** D-01..D-18 in
  `.planning/phases/03-memory-leak-root-cause-fix/03-CONTEXT.md`
