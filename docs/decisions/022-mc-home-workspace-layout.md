# ADR-022 — `~/.mc/` Home + Standardized Workspace Layout

**Status:** Accepted
**Date:** 2026-04-21
**Scope:** Infra/Runtime · Backend/Provisioning · Agent Protocol
**Supersedes:** —

_Translated from German 2026-12; content unchanged._

## Context

After the phase 2 migration (ADR-020/021), the workspace configuration
was in three inconsistent states at the same time:

1. **The `agent.workspace_path` DB field** had a mix of host paths
   (`/Users/YOUR_USER/.openclaw/workspace-rex`) and container paths
   (`/workspace/Projects/`) — backend and agent read the same field,
   but from different perspectives.
2. **Docker volume mounts** were unevenly distributed: FreeCode / Tester /
   Researcher / Sparky had `~/Workspace:/workspace` mounted, Rex /
   Davinci / Shakespeare / Deployer had no workspace mount at all.
3. **The `.mc-scratch/` + `.mc-deliverables/{task_id}/` convention** from PR #48
   presupposed that a writable workspace exists — but it is
   not reachable from the container when the backend's workspace path
   points to the host (`~/.openclaw/workspace-<slug>`) and
   is not mounted in the container.

In addition: the whole system has been called "Mission Control" since ADR-014/019
— `~/.openclaw/` is a historical relic of the openclaw
gateway era and offers no clear boundary between gateway files and
MC's own files.

## Decision

A new MC home under **`~/.mc/`**, strictly separated from `~/.openclaw/`.
Clear subdir structure, uniform host/container path translation.

### Filesystem layout (host)

```
~/.mc/
├── agents/<slug>/           # Agent config: SOUL.md, HEARTBEAT.md, agent.env,
│   │                        # claude-config/ — what used to be in ~/.openclaw/agents/
│   └── claude-config/
├── workspaces/<slug>/       # Per-agent workplace (rw mount → /workspace)
│   ├── projects/<project>/  # Git clone per project, persistent
│   │   └── .worktrees/
│   │       └── <task-slug>/ # Per-task worktree (git worktree add)
│   │           ├── .mc-scratch/         # gitignored
│   │           └── .mc-deliverables/<task_id>/  # committed
│   └── adhoc/<task-slug>/   # Tasks without project_id
├── deliverables/<slug>/     # What used to be ~/.mc-deliverables/<slug>/
├── mcp-servers/             # MCP server definitions
├── plugins/                 # Shared CLI plugins (claude-code plugins)
├── skills/                  # Custom skills (mc-debug, mc-tdd, …)
├── backups/                 # DB + config backups (future)
└── logs/                    # Central log storage (optional)
```

### Docker mount standard (per cli-bridge agent)

```yaml
volumes:
  - ${HOME}/.mc/agents/<slug>/claude-config:/home/agent/.claude
  - ${HOME}/.mc/mcp-servers:/mc-servers:ro
  - ${HOME}/.mc/workspaces/<slug>:/workspace                  # rw, workplace
  - ${HOME}/Workspace/Projects:/workspace-ref:ro              # ro, the operator's code
  - ${HOME}/.mc/deliverables/<slug>:/deliverables
```

### Per-agent `/workspace-ref:ro` policy

A read-only mount on `~/Workspace/Projects/` (not the `~/Workspace/` root!)
exists only for agents that need code access:

- **They get it:** Rex, FreeCode, Sparky, Tester, Deployer, Researcher
- **They do NOT get it:** Shakespeare (writer), Davinci (visual) —
  security reduction, they do not need code access.

The mount is limited to `Projects/`, not the `~/Workspace/` root, so that
private subfolders (`.ssh`, `Library`, Downloads) do not leak. `.env` files
in project roots are marked separately in the agent SOUL as *"never read"*.

### Host/container path translation

`agent.workspace_path` always stores the **host path** (what the backend
sees). Dispatch templates and SOUL rendering translate to the
container path via `_container_workspace_path(host_path, agent)`:

- `~/.mc/workspaces/<slug>/…` → `/workspace/…` (cli-bridge agents)
- `~/.openclaw/workspace-<slug>/…` → `/workspace/…` (legacy fallback)
- Boss (host runtime) + Henry (openclaw) continue to see host paths

### Boss + Henry specifics

- **Boss:** `workspace_path = ~/Workspace` (host runtime, no mount,
  has direct filesystem access).
- **Henry:** `workspace_path = ~/Workspace/Projects` — Henry is a
  messenger, but needs lookup capability when the operator asks him to briefly
  look something up in the code.

### Backward compatibility via symlink

Instead of refactoring 60+ code files to new paths: symlinks
`~/.openclaw/agents → ~/.mc/agents`, `~/.openclaw/mcp-servers →
~/.mc/mcp-servers` etc. Old code paths follow transparently. Progressive
code migration in later PRs.

## Alternatives

- **Stay with `~/.openclaw/`.** Rejected — the name gap between system
  ("Mission Control") and home dir confuses future me. Cleaner now.
- **`~/.mission-control/` instead of `~/.mc/`.** Rejected — too long for
  daily CLI use (`cd ~/.mc/agents/rex` beats autocomplete with one
  input, `~/.mission-control/` needs multiple tabs).
- **Shared `/repos/` for all agents instead of a per-agent clone.** Rejected
  — git worktrees on a shared `.git/` have race conditions with 8
  parallel agents. A per-agent clone (300 MB × N projects per agent)
  is disk-friendly enough.
- **All agents get `~/Workspace/`:/workspace-ref:ro**. Rejected —
  Shakespeare/Davinci really have no need to read code; an ro mount on
  the operator's private folders is unnecessary attack surface.

## Consequences

### Positive

- **One host dir per system:** `~/.mc/` = MC; `~/.openclaw/` remains only
  for real openclaw gateway files (currently effectively empty).
- **Uniform mount structure:** all 7 Docker agents have
  symmetric mounts. New agents are created 1:1 from the template.
- **Clear host/container separation:** the backend works with host paths,
  the agent sees container paths. The translation layer is central in
  `_container_workspace_path()`.
- **Clean `.mc-scratch/` + `.mc-deliverables/` flow:** the workspace is
  guaranteed writable for the agent. The path in dispatch prompts
  is the path the agent really sees.
- **Security reduction:** Shakespeare/Davinci without code access. Mounts
  on `~/Workspace/Projects/` (not root) — private dirs protected.
- **Backup centralization:** `~/.mc/backups/` as a single place for DB
  and config archives (later).

### Negative

- **One-time migration effort:** rsync of 18 GB (~15 min),
  Docker recreate, Alembic migration 0087. But reversible with backup +
  symlink fallback.
- **`/workspace-ref:ro` security consideration:** the agent sees `.env` if
  the operator has any in repo roots. Policy in agent SOUL: "Never read `.env`".
  Not technically enforced (an ro mount prevents write, but
  read is by design). Accepted residual risk.
- **Code path references in 60+ files are semantically outdated** (they reference
  `~/.openclaw/`). Functionally OK thanks to the symlink, but for readability
  progressive PRs should update the paths to `~/.mc/`.

## Rollout

1. Pre-backup: `./backup.sh` (DB + `~/.openclaw/` tarball) + rsync mirror
   `~/mc-preworkspace-migration-YYYY-MM-DD/`.
2. Stop Docker agents (`docker compose -f docker/docker-compose.agents.yml down`).
3. Filesystem: `rsync -a ~/.openclaw/ ~/.mc/`, then `rsync -a ~/.mc-deliverables/ ~/.mc/deliverables/`.
4. Agent workspace dirs: `mv ~/.openclaw/workspace-<slug> ~/.mc/workspaces/<slug>` (per agent).
5. Symlinks for backward compat: `ln -s ~/.mc/agents ~/.openclaw/agents.link` (do not
   overwrite the old dirs, only create a `.link` alias).
6. Alembic upgrade head (brings migration 0087 → `agent.workspace_path`
   to `~/.mc/workspaces/<slug>`).
7. Docker-compose.agents.yml already uses the new structure → recreate agents
   (`docker compose -f docker/docker-compose.agents.yml up -d
   --force-recreate`).
8. Smoke test: `docker exec mc-agent-rex bash -c "ls /workspace && mc --version"`.

## Known exception: `docker/docker-compose.agents.yml` (2026-08-20)

This ADR says: **all per-operator generated state lives under `~/.mc/`**,
outside the repo — precisely so that product code and its owner's machine
do not mix. One file does not follow this.

`docker/docker-compose.agents.yml` is updated at runtime
(`compose_renderer.py`) and describes the operator's own fleet. Until
2026-08-19 it was even under version control; since then it is gitignored — but
it still lives **in the repo folder**. That contradicts this ADR,
and it is deliberately left open, not overlooked:

**What really hurts about it**
- `git clean -fdx` deletes it too, along with manual adjustments that the renderer
  will never produce again.
- Every tar/zip/screenshot of the repo folder takes it along.

**Why it still (for now) lives there**
Technically the move would be feasible: `${HOME}/.mc` is mounted in the backend container at
the same absolute path (`docker-compose.yml`), so the renderer could
write there. But more hangs on it than the path:

1. **Project directory.** `docker compose` derives the project directory *and*
   project name from the FIRST `-f`. All production calls specify
   `docker-compose.yml` first, so they would be unaffected. But the documented
   ad-hoc calls specify only the agent file (`docker compose -f
   docker/docker-compose.agents.yml restart mc-agent-<slug>`, among others in ADR-024
   and `docs/agent-configuration-standard.md`). After the move their
   project directory would point to `~/.mc`: `env_file: docker/.env.shared` would no longer
   resolve, and the project would be called `mc` instead of `mission-control` — so
   `external: true` on `mission-control_default` would hit nothing. Each
   of these calls would then need `--project-directory`.
2. **About twenty occurrences** in code, scripts, docs and ADRs.
3. **A second migration of the same file within one release** — the
   first (out of version control) is only just rolling out.

**Decision:** The move is a step of its own, not an appendage of the
OSS split. Until then the exception counts as documented here. Whoever tackles the move
starts with point 1 — it is the only one that breaks silently.

## References

- Key files:
  - `backend/alembic/versions/0087_workspace_layout_mc_home.py`
  - `backend/app/services/dispatch.py` → `_container_workspace_path()`
  - `docker/docker-compose.agents.yml` — new mount structure
- Related ADRs:
  - ADR-006 — Jinja2 templates as SSoT (backend → templates → files)
  - ADR-013 — settings.json as a real copy in the Docker mount
  - ADR-019 — Claude fleet hybrid
  - ADR-020 — Harness phase 2 (mc CLI + progress SSoT)
