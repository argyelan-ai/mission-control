# ADR-013 — MC V2 Docker agents live deployment + 8 deployment lessons

**Status:** Accepted
**Date:** 2026-04-08
**Scope:** Infra/Runtime

_Translated from German 2026-12; content unchanged._

## Context

The MC V2 design (2026-04-07, see [spec](../../MC-CLI-TMUX-PATCH/docs/superpowers/specs/2026-04-07-mc-v2-full-design.md)) was fully specified and implemented: Docker agents with HTTP poll and PTY browser terminal. During the actual live deployment on 2026-04-08, eight deployment bugs appeared that the plan had not anticipated. This ADR documents the lessons.

## Decision

All 8 bugs were fixed, Docker V2 has been live in production since 2026-04-08. This ADR documents the causes and fixes — **not to justify the decision** (that was clear), but **so that the lessons are not lost** and not repeated in future Docker changes.

## The 8 deployment bugs

### Bug 1: Docker socket permission denied in the backend

**Symptom**: The backend could not issue `docker exec` or `docker restart` commands → 500 errors in the sessions page terminal.

**Root cause**: Docker socket `/var/run/docker.sock` is `srw-rw---- root:root`. The backend container runs as a non-root user.

**Fix**:
- `group_add: ["0"]` in the `docker-compose.yml` backend service (adds the root group for docker.sock access)
- `docker` CLI installed in `backend/Dockerfile`

### Bug 2: Network isolation (`mc-net` vs `mission-control_default`)

**Symptom**: Agent containers could not reach the backend → `curl: (6) Could not resolve host: backend`

**Root cause**: The V2 plan had specified `mc-net` as the agent network. The main stack, however, had `mission-control_default`. Two isolated Docker networks → no communication.

**Fix**:
- `docker/docker-compose.agents.yml`: network switched from `mc-net` → `mission-control_default`
- `MC_API_URL` default from `http://mc-backend:8000` → `http://backend:8000` (matching container name)
- Documented that the main stack must be started **first** (it creates the network)

### Bug 3: tmux zombie due to `/sbin/nologin` shell

**Symptom**: `docker exec mc-agent-boss tmux attach` → zombie process, session unusable.

**Root cause**: `adduser -S agent` on Alpine creates the user with `/sbin/nologin` as login shell. tmux uses the login shell to run window commands → `nologin` exits immediately → tmux window closes → the server loses its last session → zombies.

**Fix**: `adduser -S -s /bin/sh agent -G agent` in the Dockerfile — explicitly set `/bin/sh` as the shell.

**Lesson**: Alpine's default shell for system users is not usable. Always use `-s /bin/sh` with `adduser -S` on Alpine.

### Bug 4: `docker exec` found the wrong tmux socket

**Symptom**: `docker exec -it mc-agent-boss tmux attach-session -t boss` → "no server running on /tmp/tmux-0/default"

**Root cause**: `docker exec` without `-u agent` runs as `root` in the container. tmux stores sockets per user ID under `/tmp/tmux-{uid}/`. The agent tmux is under `/tmp/tmux-100/`, but root looks in `/tmp/tmux-0/`.

**Fix**: `docker exec -itu agent {container} tmux attach-session -dt {session}` — explicit `-u agent` + `-d` (detach other clients).

### Bug 5: PID 1 CPU spike to 40-60% per agent

**Symptom**: `docker stats` showed ~50% CPU for every agent. 10 agents = 5 CPUs just for waiting.

**Root cause**: `while true; do wait; done` in `entrypoint.sh`. The POSIX `wait` semantics: without arguments it waits for all background jobs (`&`). But `entrypoint.sh` had not started any background jobs — all `tmux` calls are foreground commands. `wait` returns immediately → tight loop → 100% CPU.

**Fix**: `exec sleep infinity` as PID 1 keep-alive. No CPU spin.

**Additionally**: POLL_INTERVAL from 2s → 5s. 10 agents × 2s = 5 backend requests/s, 64% backend CPU. At 5s → 2 req/s, 1% CPU.

**Lesson**: `while true; do wait; done` only makes sense as a zombie reaper if there are explicitly background jobs. For a pure PID 1 keep-alive → `sleep infinity`.

### Bug 6: Keyboard input was lost

**Symptom**: In the browser terminal the operator could not type. Text did not appear in openclaude.

**Root cause**: Frontend `term.onData((data) => ws.send(data))` sends plain text (e.g. `"a"`, `"\x1b[A"` for the arrow key). Backend `write_to_pty()` parsed **every** text message as JSON → `JSONDecodeError` on simple keystrokes → `except` caught the error → input dropped.

**Fix**: If the JSON parse fails OR if the parsed value is not a dict with a known `type` → pass on to the PTY as raw input:

```python
try:
    data = json.loads(text)
    if isinstance(data, dict) and data.get("type") in ("resize", "input"):
        # handle structured
        handled = True
except (json.JSONDecodeError, ValueError):
    pass
if not handled:
    os.write(master_fd, text.encode())
```

**Lesson**: With dual-format WebSocket messages (JSON control + raw text), **never** JSON-parse in a catch-all try. Always fall back to raw text.

### Bug 7: Endpoint conflict `/agents/docker-sessions` → 422

**Symptom**: The sessions page showed "Verbindung zum Backend fehlgeschlagen" (German UI string; "connection to the backend failed"). Backend logs: `GET /api/v1/agents/docker-sessions 422 Unprocessable Entity`

**Root cause**: Route `/agents/docker-sessions` (from `cli_terminal.py`) and route `/agents/{agent_id}` (from `agents.py`). FastAPI matches routes in the order of router inclusion. `agents.router` was included before `cli_terminal.router` → `{agent_id}` matched first → "docker-sessions" is parsed as a UUID → 422.

**Fix**: Route renamed from `/agents/docker-sessions` → `/docker-sessions/agents` (no prefix conflict any more).

**Lesson**: With FastAPI routes with prefix conflicts (e.g. `/agents/{id}` vs `/agents/xyz`), **never** rely on router inclusion order. Instead: choose route names so that no conflict arises, or document the router order explicitly.

### Bug 8: Bypass permissions dialog on every start (two nested bugs)

**Symptom**: Every agent showed the "Bypass Permissions Mode" warning dialog at start, although `skipDangerousModePermissionPrompt: true` was in settings.json.

**Root cause A — symlink in the Docker mount broken**:
`cli-bridge.py` created `claude-config/settings.json` as a **symlink** to `../settings.json`. On the host that works — but the Docker container only mounts `claude-config/` to `/home/agent/.claude`. The parent directory (`~/.openclaw/agents/{slug}/`) is not mounted. In the container the symlink resolves to `/home/agent/settings.json` → does not exist → settings.json unreadable → default behavior (show dialog).

**Root cause B — `enabledPlugins` schema error**:
After fixing the symlink → settings.json was now readable, but the bypass dialog appeared **anyway**. Reason: `enabledPlugins` was rendered in `cli-bridge.py` as an **array** (for non-claude-binary agents). openclaude, however, expects a **record/object** `{key: boolean}` according to the schema (`exports_external.record(exports_external.string())`). Schema validation failed → openclaude **discarded the entire settings.json** → `skipDangerousModePermissionPrompt` was ignored → dialog appeared.

**Fix**:
- **A**: cli-bridge.py now writes `claude-config/settings.json` as a **real copy** instead of a symlink. Both paths (`~/.openclaw/agents/{slug}/settings.json` and `~/.openclaw/agents/{slug}/claude-config/settings.json`) render from the same Jinja2 template → stay in sync automatically.
- **B**: `enabledPlugins` is **always** rendered as a dict `{k: True for k in plugins}`, the `is_claude_bin` check is dropped. openclaude IS Claude Code (fork) and uses the same schema.

**Lesson**: Docker mounts and symlinks are dangerous. Symlinks to paths **outside** the mount volume break silently. For a Docker-compatible design: copy real files instead of symlinks. Additionally: schema validation errors in tools like openclaude are **often silent** (the file is discarded, no error log) — always verify schema definitions before rendering exotic formats.

## Consequences

### Positive
- **Docker V2 runs stably**: 10 agents in production since 2026-04-08
- **Live debugging via browser terminal**: the operator can watch and intervene in any agent live
- **Documented lessons**: these 8 bugs will not recur (ADR + memory files)
- **Better tests conceivable**: an integration test could be written for each of these bugs

### Negative
- **No bug was "in the plan"**: shows that design specs cannot fully cover deployment reality
- **A lot of manual debugging**: 8 bugs × manual root cause analysis = 3-4 hours of session time
- **Template/mount coupling**: cli-bridge.py is now Docker-aware (no symlinks) — that was not the original scope
- **Comment drift**: the `cli-bridge.py` comment "claude binary expects dict, openclaude expects array" was wrong — comments go stale, in debug sessions always verify code AND comments

## References

Commits (chronological; commit subjects are quoted verbatim, mostly German):
- `727adf8` — feat: MC V2 Docker agents — live PTY terminal in browser (Bugs 1-4)
- `ec84e5d` — fix: Docker agent CPU-Spike — 3 Ursachen behoben (Bug 5) (German subject: "3 causes fixed")
- `f3a929f`, `a6ebc21`, `91052a5` — Terminal keystrokes + scroll + skip-permissions flags (Bug 6)
- `4f95fe2` — feat: Sessions Lifecycle-Buttons + Text-Auswahl + Endpoint-Konflikt-Fix (Bug 7) (German subject: "text selection")
- `7a840cd` — fix: cli-bridge settings.json — Kopie statt Symlink für Docker-Kompatibilität (Bug 8a) (German subject: "copy instead of symlink for Docker compatibility") <!-- lang-de-ok -->
- `892c137` — fix: enabledPlugins immer als dict — verhindert Schema-Validation-Fehler (Bug 8b) (German subject: "always as dict — prevents schema validation errors") <!-- lang-de-ok -->

Memory files with details:
- `feedback_docker_pid1_wait.md` — Bug 5
- `feedback_terminal_keystroke_forward.md` — Bug 6
- `feedback_docker_symlink_settings.md` — Bug 8a
- `feedback_enabledplugins_dict.md` — Bug 8b

Related: ADR-003 (triple runtime), ADR-011 (HTTP polling), ADR-006 (templates), V2 design spec.
