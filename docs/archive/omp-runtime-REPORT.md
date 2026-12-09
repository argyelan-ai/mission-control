# omp + Qwen Runtime — Final Report

**As of:** 2026-07-02 · **Worktree:** `.worktrees/omp-runtime` (branch, from `main`) · **Not merged, nothing built, nothing switched — everything GATED.**

---

## 1. Exec Summary — honest assessment

**Verdict: code + routing + tests are DONE and green. Registering + live switch are READY, but not yet proven against a real container/Qwen.**

| Area | Status |
|---|---|
| Routing (Image, Token, .env, Readiness) | ✅ Done, verified against real code, tests green |
| `bridge.py --serve` (poll loop + lifecycle) | ✅ Actually implemented (was still open in the design) |
| Backend-Tests (12 omp) + Bridge-Tests (7 serve + 17 golden) | ✅ 36/36 green |
| ADR-045 + ARCHITECTURE.md §6 | ✅ Present |
| Docker-Image `mc-omp-agent` build | ⛔ GATED — never built |
| Register runtime row in DB | ⛔ GATED — seed prepared, not applied |
| Switch the agent live | ⛔ GATED — needs build + a human |

**What still stands between us and a working live switch (hard gates, not a code problem):**
1. **Model ID unconfirmed.** The seed uses `nvidia/Qwen3.6-35B-A3B-NVFP4`. The **hermes** entry on the **same** vLLM (`:8000`) names `Qwen/Qwen3.6-35B-A3B-FP8`. A vLLM serves **one** model ID → at most one is right. **Before the switch, query `GET http://192.0.2.20:8000/v1/models` and set the real ID.** Wrong ID = omp does not start → every task immediately `blocked` (terminal, but 100% non-functional).
2. **omp package pin untested.** `ARG OMP_PACKAGE=omp@16.2.13` — vendor/name/pin must be confirmed before the first `docker build`.
3. **Live sentinel/reflection unverified.** The `TASK_COMPLETE` + 4-field reflection contract is tested only against synthetic/Qwen-shaped fixtures. Reliability on real Qwen (false pos/neg) is a phase-2 gate.

---

## 2. What was built

### Routing — exactly 3 branch points, **zero** duplicated token routing
| Point | File:line | Change |
|---|---|---|
| (a) Image choice | `compose_renderer.py:71-93` | `if rt_type=="omp": return OMP_IMAGE` (`mc-omp-agent:latest`), **before** the openclaude allowlist (previously returned `None` → broke `detect_image_change`). 3-way anchor in `_build_new_agent_block`. |
| (b) .env token (single path) | `internal.py:55-67` `build_runtime_env` | Explicit `omp` branch analogous to `hermes` → `OPENAI_BASE_URL` + `OPENAI_MODEL` from `runtime.endpoint`/`.model_identifier`. **No** anthropic tokens, **no** vault lookup (test: `assert_not_called`). |
| (c) docker_agent_sync .env | `docker_agent_sync.py:212,304-320` | **No new branch.** Slug `omp-qwen` is non-anthropic → falls into the existing OpenAI branch. **That is the "no duplication" guarantee.** |

### Readiness — the subtle, corrected point
- `wait_for_agent_healthy` + `_wait_for_window_ready` (`docker_agent_sync.py:551,783,813`): routes to the **pane scrape** when `respawn_mode` **OR** `ready_signals` is set.
- **Why it matters:** the first agent switch (openclaude → omp) is **cross-image** → `respawn_mode=False`. Without the `ready_signals` path, `docker inspect "running"` would have sufficed → **false positive** on a crash-looping bridge (tmux is PID 1). Now it scrapes for `OMP_BRIDGE_READY`; `ready_signals` **replaces** the glyph tuple (no `$ ` false hit). `agent_runtime_switch.py` passes `ready_signals=('OMP_BRIDGE_READY',)` only when `runtime_type=='omp'`.

### Image / Entrypoint / Bridge
- `docker/omp-bridge/bridge.py`: `--serve` **real** — `serve_loop` (poll `/api/v1/agent/me/poll` → ack dedup on `dispatch_attempt_id` → `drive_live_run` → always terminal `finish|blocked`), `McCliLifecycle` (shells out to `mc ack/finish/blocked`, context via env), prompt wrapping (`TASK_COMPLETE` + reflection), `container_workspace_path` (host→`/workspace`), `_default_model_selector` (`qwen-spark/<model>`). Prints `OMP_BRIDGE_READY` exactly once after the first poll.
- `entrypoint.sh`: MC bootstrap, **drops** the wrong `ANTHROPIC_OAUTH_TOKEN` re-export, renders omp `models.yml` (provider `qwen-spark`, `auth: none`) at the profile path `$HOME/.omp/profiles/mc-agent/agent/models.yml`, 3-window tmux.
- `Dockerfile`: `omp` install (`ARG OMP_PACKAGE=omp@16.2.13`) + `mc-cli` COPY/install. **Build stays GATED.**
- `omp-recycler.sh`: `PROCESS_NAME=bridge.py`, respawns window 0 via `tmux respawn-pane -k`, never kills idle while `.task-active.lock` is held.

### Registration script
`docker/omp-bridge/register-omp-runtime.sh` — idempotent (`POST /api/v1/runtimes/db`, 409 = already exists).

### Tests — passed (freshly verified)
```
tests/test_omp_runtime.py .................... 12 passed in 1.91s
docker/omp-bridge/tests/test_serve_loop.py .... 7 passed, 0 failed
docker/omp-bridge/tests/test_bridge.py ........ 17 passed, 0 failed
```
Broad selection `-k "runtime or build_runtime_env or image or switch or omp"`: **311 passed, 1 failed** — the only failure (`test_hermes_skill::test_frontmatter_complete`) is **pre-existing + environment-related** (reads `~/.hermes/skills/.../SKILL.md`, which does not exist on this machine), **independent** of the omp work.

---

## 3. How it appears in the UI + becomes selectable for the agent

**Runtimes row** (from the `runtimes.json` seed, `slug=omp-qwen`):

| Field | Value |
|---|---|
| Display name | **omp headless (Qwen)** |
| runtime_type | `omp` (new, distinct) |
| Endpoint | `http://192.0.2.20:8000/v1` (DGX-Spark Qwen vLLM) |
| Model | `nvidia/Qwen3.6-35B-A3B-NVFP4` (⚠ check against `/v1/models` before the switch) |
| Image | `mc-omp-agent:latest` (derived from `runtime_type`, not a field) |
| supports_tools / reasoning / streaming | true / true / true |
| enabled | true · ui_order 10 · role_tags `[coder, general]` |

- **Visible** on `/runtimes` after step 2 (register).
- **Selectable for the agent:** `validate_compatibility` returns **zero warnings** for omp (enabled + supports_tools) and no hard error for a cli-bridge agent → "omp headless (Qwen)" appears in the agent runtime selection.
- **Note (UX, non-blocking):** `runtime_manager.get_runtime_state` has no omp case → the runtime card shows **"unknown"** instead of probing reachability (hermes behaves identically). Optional fix: add `'omp'` to the `('openai_compatible','cloud')` probe tuple (`runtime_manager.py:383`).

---

## 4. GATED PRODUCTION STEPS (human, in this order — each reversible)

```bash
# --- 0. VERIFY (worktree venv + bridge suites) — already green ---
cd <repo-root>/backend
.venv/bin/python -m pytest tests/ -k "runtime or build_runtime_env or image or switch or omp" -q
cd .. && OMP_TASK_LOCK_FILE=/tmp/omp.lock python3 docker/omp-bridge/tests/test_serve_loop.py \
  && python3 docker/omp-bridge/tests/test_bridge.py

# --- PRECHECK (Gate 1): confirm the real model ID, resolve the conflict with hermes ---
curl -s http://192.0.2.20:8000/v1/models | jq '.data[].id'
#  -> if the ID does NOT match runtimes.json (nvidia/Qwen3.6-35B-A3B-NVFP4):
#     adjust backend/config/runtimes.json:omp-qwen.model_identifier BEFORE building/registering.

# --- 1. BUILD (GATED: docker build). Override the omp pin via --build-arg if needed ---
scripts/build-agent-images.sh mc-omp-agent        # materializes mc-cli/ + builds mc-omp-agent:latest
#  REVERSIBLE: docker image rm mc-omp-agent:latest

# --- 2. REGISTER (GATED: writes the real DB). Idempotent ---
bash docker/omp-bridge/register-omp-runtime.sh     # POST /api/v1/runtimes/db (409 = already exists)
#  OR seed path: `docker compose up -d backend` -> lifespan seed_runtimes() (INSERT-only)
curl -s localhost:8000/api/v1/runtimes | jq '.[] | select(.slug=="omp-qwen")'   # appears in /runtimes
#  REVERSIBLE: first switch the agent back (reverse of step 3), THEN
#    PATCH /db/omp-qwen {"enabled":false}  (preferred over DELETE while an agent references it)

# --- 3. SWITCH the agent (GATED: recreates the container, CROSS-image -> respawn_mode=False) ---
curl -s -X PATCH localhost:8000/api/v1/agents/<agent-id> \
  -H 'content-type: application/json' -d '{"runtime_id":"<omp-qwen-uuid>"}'
#  Health check scrapes window 0 for OMP_BRIDGE_READY (NOT docker inspect).
#  No sentinel within HEALTH_TIMEOUT_RECREATE -> automatic _rollback to openclaude.
#  REVERSIBLE: same PATCH back to the old runtime_id (switch service force-recreate).

# --- 4. VERIFY: dispatch one smoke task; it must resolve to finish|blocked (never stuck in_progress) ---
```

**Reversal order matters:** *first* switch the agent back (the container goes cleanly onto the right image), *then* set the row `enabled=false`/delete it. The other way round, `DELETE` (ON DELETE SET NULL) only nulls `agent.runtime_id` and leaves the agent on the omp container with no binding (half-reverted).

---

## 5. Risks + open questions

### Risks (mostly unverified without a real container/switch)
| Sev | Risk |
|---|---|
| **high** | **Model ID conflict** with hermes (see §1). Wrong ID → 100% `blocked`. The precheck is a mandatory gate. |
| **medium** | **`McCliLifecycle` swallows the mc CLI exit code** (`bridge.py:861-875`): if `mc finish` fails transiently (network/reflection rejected), the task stays `in_progress` — exactly the silent hang this runtime is meant to close, open again for the finish-reject case. **Recommended fix before live:** on a failed `finish` → fall back to `mc blocked`; on a failed up-front `ack` → do not start the task. |
| **medium** | **The terminal guarantee is local**, not backend-verified — the bridge guarantees that a terminal mc command is *invoked*, not that the backend transition succeeded. |
| **medium** | **omp package pin** (16.2.13) + Dockerfile build never executed. |
| **low** | **Reflection contract in 3 copies** (`constants.py`, `mc_cli`, `bridge.py`) — drift → the bridge classifies FINISH, `mc finish` rejects. Drift test recommended. |
| **low** | **Cancel/stop observed only after the bounded run** (serve_loop is synchronous); no mid-run abort. Bounded by the watchdog (~17 min). |
| **low** | **Sessions terminal** shows bridge.py logs instead of an interactive pane — UX confirmation open. |
| **low** | **`get_runtime_state` = "unknown"** for omp (UX, see §3). |

### Open questions (phase-2 gates)
1. Real Qwen model ID via `/v1/models` — and correct the hermes entry at the same time (one of the two is stale).
2. `TASK_COMPLETE` + 4-Feld-Reflection: reliability on **real** Qwen (false pos/neg count) — the one real captured stream had no sentinel and blocked correctly.
3. Finally confirm the omp vendor/name/pin before `docker build` runs.
4. Harden the `mc finish` failure path (fall back to `mc blocked`) so the terminal guarantee is backend-verified.
5. `cwd` delivery: confirm `dispatch._container_workspace_path` for `omp --cwd` + null-workspace fallback (ad-hoc task).
6. Until phase 2, the first live switch may end in an auto-rollback — that is the **safety net**, not data loss.
