# ADR-058 — CLI tool updates from the user's point of view (manifest + host-bridge build + rolling recreate)

**Status:** Accepted
**Date:** 2026-07-05
**Scope:** Infra/Runtime · Backend/DB · Backend/Services · Frontend/Runtimes

_Translated from German 2026-12; content unchanged._

## Context

The three agent CLI tools (`openclaude`, `claude`, `omp`) are baked into the Docker images,
with inconsistent pinning: `openclaude` as a literal in the
Dockerfile (`@gitlawb/openclaude@0.7.0`), `claude` completely unpinned
(`install.sh` pulls latest on every rebuild), `omp` already with `ARG
OMP_VERSION` + sha256 pin (ADR-045). An update used to require a
Dockerfile edit + manual rebuild + manual container recreate — unreasonable for
downstream users (open-source release since ADR-043), and the backend
knew nothing about installed or available versions.

Alternatives for the update path itself:

- **GHCR publish of the finished agent images**, the backend pulls via `docker
  pull`. Closer to "one-click", but a new CI release branch (image matrix ×
  CLI version) and a release cadence that would have to be
  decoupled from the CLI release cadence.
- **Local rebuild on the host**, triggered by the backend. Downstream already builds
  the agent images locally today (`docs/setup/first-agent.md`,
  `scripts/build-agent-images.sh`) — no new building block, just a
  remote control for the existing script.

And for the question of where the target version comes from:

- **DB table** for actual/target versions. Requires a new migration + model just
  for three lines of configuration, and the value would have to exist again as a file
  (Dockerfile `ARG`) on every build anyway — two sources for the same
  fact.
- **`latest` at build time** (as `claude` so far). Not reproducible,
  no control over the time of the update, no rollback anchor.
- **File manifest** (`docker/cli-versions.json`) that is read by both the build script
  and the backend (and written by the backend).

## Decision

1. **Update path v1 = local rebuild, no GHCR publish.** The build still runs
   on the host via `scripts/build-agent-images.sh`, now
   triggered remotely by the backend instead of manually. GHCR publish remains a
   documented v2 (see below).
2. **`docker/cli-versions.json` is the single source of truth** for
   target versions (+ `omp` sha256). Committed, not a secret. Read by
   `scripts/build-agent-images.sh` (passes values through as `--build-arg`,
   CLI override `--version X` remains possible) and by
   `backend/app/services/cli_versions.py`; written (atomically: tmp + rename)
   by the update orchestrator. Each built image additionally carries the
   OCI labels `mc.cli.name` / `mc.cli.version` / `mc.image.built-at`, read
   via `docker image inspect` for the actual state — no separate
   "what is installed" tracking needed.
3. **The build runs on the host via the CLI bridge, never in the backend container.**
   The Docker socket proxy deliberately has `BUILD: 0` (ADR-047 — image builds
   fundamentally run on the host). `scripts/cli-bridge.py` gets
   `POST /agent-images/build` for this (starts `build-agent-images.sh <tool>` as a
   background subprocess, log to `~/.mc/logs/agent-image-build-<tool>.log`,
   409 if a build is running) + `GET /agent-images/build/status` (polling) +
   `POST /agent-images/omp-sha256` (TOFU digest computation when the
   GitHub release provides no asset digest). Precedent: plugin installs
   already run through the same bridge (port 18792).
4. **UI on `/runtimes`, new section "CLI-Tools"** instead of a separate page —
   CLI versions conceptually belong to the same "what powers my agents"
   cockpit as the LLM runtime registry.
5. **Update check periodic, no auto-update.**
   `services/cli_update_check.py` runs as a singleton loop (pattern like
   `runtime_watcher.py`/`intelligence.py`: asyncio task, Redis lock against
   multi-worker, `settings.cli_update_check_interval` default 6h, `0` = off)
   and caches `{installed, target, latest, update_available}` per tool in
   Redis (`mc:cli:versions`). Sources: npm registry `GET
   registry.npmjs.org/<pkg>/latest` for `openclaude`/`claude`, GitHub releases
   `api.github.com/repos/can1357/oh-my-pi/releases/latest` for `omp`.
   `target=None` (manifest lacks a version) deliberately does **not** count as an
   update signal. An update is reported only once per new version as a
   `cli.update_available` event (dedup against the Redis cache), never
   executed automatically.
6. **Update orchestration** (`services/cli_update_runner.py`), one click =
   one run, Redis lock `mc:cli:update-lock` (TTL 1800s, owner-checked
   release, TTL renewal during the run):
   1. Bump the manifest.
   2. Trigger the bridge build, poll `GET /agent-images/build/status`,
      progress (phase + log tail) to `mc:cli:update-progress` (TTL 1800s)
      for UI polling.
   3. **Build failure:** the old image tag stays untouched (Docker replaces
      the tag only on success) → manifest rollback to the old version,
      event `cli.update_failed`, lock released. The manifest rollback happens
      **only** while there is no build success — after a successful
      build the new version is the truth, even if a later step
      fails.
   4. **Success:** agents of the affected harness (`agents.harness`) are
      marked — idle ones immediately `force_recreate` (`docker compose up -d
      --force-recreate --no-deps`, existing path from
      `agent_runtime_switch`), busy ones → `agents.pending_recreate = true`
      (migration `0147`). A new watcher tick after
      `runtime_propagation.sync_pending_agents()` (`mark_agents_for_recreate`
      / `recreate_pending_agents`, ADR-054 mechanics reused, but
      `force_recreate` instead of `docker restart`, because the image changed,
      not just the runtime config) works off pending agents.
      Circuit breaker after 3 failed attempts (analogous to ADR-054).
   5. Event `cli.updated` + a note in the UI: the manifest change in the repo
      is uncommitted — committing is deliberately the user's job, no auto-commit
      into the repo from the backend.
7. **API** `routers/cli_tools.py` under `/api/v1/cli-tools`: `GET ""` (list,
   `require_user`), `POST /check` (force a check), `GET /update-status`
   (progress for polling), `POST /{tool}/update` → 202 (`operator` role only,
   409 if an update is running).

## Alternatives

- **GHCR pull instead of a local build** → rejected for v1: new release matrix
  needed (image × CLI version), CLI release cadence ≠ MC release cadence,
  downstream already builds locally today. Remains a valid v2 (see below).
- **Target versions in the DB instead of the file manifest** → rejected: the value
  would have to exist as a file (Dockerfile `ARG`) at build time anyway; a
  manifest in the `docker/` directory is the only source that both
  the build script and the backend can read without duplication, and it stays
  reviewable in the Git diff.
- **`npm install -g` in the container entrypoint on every start** (instead of baking the version
  into the image) → rejected: makes every container start
  network-dependent and non-reproducible (exactly the problem that already exists with
  `claude` today), and undermines the goal "versions are
  explicit and verified before they go live".

## Consequences

### Positive
- All three CLIs are now uniformly version-pinned and visible in the backend
  (actual/target/latest), instead of being implicitly buried in the Dockerfile.
- An update is a UI click instead of Dockerfile edit + manual rebuild +
  manual recreate — a clear improvement in downstream reasonableness.
- Build errors have no consequences for running agents (old tag stays active,
  manifest rollback), no half-state.
- Busy agents are not hard-recreated in the middle of a task — they catch up on the
  recreate at the next watcher tick (reuses the
  ADR-054 propagation mechanism instead of building a second pending logic).
- No new network path: the build runs consistently on the host via the
  existing CLI bridge, respects the Docker socket proxy rule `BUILD: 0`
  from ADR-047.

### Negative
- An update takes time (build time, typically 1–5 min depending on the image) — no
  instant swap, the polling UI has to make that transparent.
- Only one build at a time system-wide (bridge lock) — with three
  simultaneous update requests they are sequenced, not parallelized. Acceptable for
  v1 (rare action, no high-frequency path).
- After an update the manifest change stays uncommitted in the
  working directory — the user has to commit it themselves, otherwise the new
  version state is lost again on the next `git pull` / redeploy. Deliberately
  no auto-commit from the backend (no git identity baggage in the
  backend container).
- `cli_update_runner` and `runtime_propagation` now share the same
  pending-field pattern (`pending_runtime_sync` vs. `pending_recreate`) for two
  slightly different purposes (config refresh vs. image change) — when changing either
  path in future, check carefully that the
  other is not implicitly affected.

## References

- Affected files: `docker/cli-versions.json` (new, manifest),
  `scripts/build-agent-images.sh` (reads manifest, JSON via `python3 -c`, no
  new `jq` dependency), `scripts/cli-bridge.py` (`POST /agent-images/build`,
  `GET /agent-images/build/status`, `POST /agent-images/omp-sha256`),
  `backend/app/services/cli_versions.py` (actual state via
  `docker image inspect` labels), `backend/app/services/cli_update_check.py`
  (periodic check loop), `backend/app/services/cli_update_runner.py`
  (update orchestration, lock, rollback), `backend/app/routers/cli_tools.py`
  (`/api/v1/cli-tools`), `backend/app/models/agent.py`
  (`pending_recreate` column), `backend/app/services/runtime_propagation.py`
  (`mark_agents_for_recreate`/`recreate_pending_agents`),
  `backend/alembic/versions/0147_agent_pending_recreate.py`,
  `backend/app/config.py` (`cli_update_check_interval`), frontend:
  `frontend-v2/src/components/shared/CliToolsSection.tsx`,
  `frontend-v2/src/app/runtimes/page.tsx`.
- Related ADRs: ADR-043 (open-source release contract — the reason why
  downstream reasonableness matters here at all), ADR-045 (omp version pin as
  a model), ADR-047 (Docker socket proxy `BUILD: 0` — reason for the
  host-bridge detour), ADR-054 (runtime watcher — pending-agent propagation
  mechanics, reused here for `pending_recreate`), ADR-056
  (harness/provider decoupling — `agents.harness` is the axis used to identify
  affected agents after a CLI update).
- v2 (deliberately not in v1): GHCR publish of the agent images (extend the release CI matrix),
  auto-update policy (e.g. automatic patch updates),
  changelog display in the update dialog (npm/GitHub release notes).
