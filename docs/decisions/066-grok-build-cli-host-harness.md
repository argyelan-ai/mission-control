# ADR-066 — Grok Build CLI as a host-side harness

**Status:** Accepted
**Date:** 2026-07-10
**Scope:** Backend/Provisioning, Infra/Host-Bridge, Backend/Runtime

_Translated from German 2026-12; content unchanged._

> **Numbering:** This ADR was created in parallel with several branches on the same day
> and was slotted in finally after the base merge: ADR-063 (agent onboarding wizard,
> `origin/main`), **ADR-064 (HostHarnessAdapter** — the adapter layer this ADR
> applies; earlier typed as 060, renumbered to 064 on merge because 060 is the
> voice provider switch from `main`) and ADR-065 (X publisher). This ADR is
> therefore **066** (originally typed as 063).

## Context

xAI ships an official CLI coding agent with `grok build` (`brew install --cask
grok-build`, binary `/opt/homebrew/bin/grok`, v0.2.93). It runs on the host Mac and is logged in via
OAuth with the operator's X Premium+ subscription (`~/.grok/auth.json`, auto-refresh, **no API key**,
marginal cost 0). Verified spike (2026-07-10):

- Headless: `grok -p "<prompt>"` or `--prompt-file <path>`, single-turn, stdout, exit.
- `--output-format streaming-json` → NDJSON events: `{"type":"thought","data":…}`,
  `{"type":"text","data":…}`, terminal `{"type":"end","stopReason":"EndTurn","sessionId":"<uuid>",
  "requestId":"…"}`.
- Session continuity: `-s <uuid>` names a **new** session, `-r <SESSION_ID>` resumes.
- `--permission-mode default|acceptEdits|auto|dontAsk|bypassPermissions|plan`, `--cwd`, `--max-turns`.
- The CLI talks **exclusively** to the xAI cloud (`cli-chat-proxy.grok.com`) via its
  own OAuth session — no `OPENAI_*`/`ANTHROPIC_*` env configuration possible or needed.

With the `HostHarnessAdapter` layer, ADR-064 has already laid down the generic pattern for docking a second
host harness without hardcoded branches. Grok is the first test of this pattern — and
structurally **different from Hermes**: Hermes is a persistent tmux TUI, bound to a vLLM runtime,
into which dispatches are pasted as prompts. Grok is a **headless per-dispatch
subprocess** with an NDJSON stream and its own cloud — there is no tmux session and no
MC-bound model.

## Decision

Grok is integrated as the host-side harness `grok` — following the Hermes/ADR-064 model for the
shared building blocks (launchd, `agent.env`, workspace layout, provisioning dispatch), but with
a headless subprocess delivery model following the omp bridge.

### 1. `scripts/grok-bridge.py` — headless poll→dispatch→reduce→lifecycle

Pattern source: `scripts/hermes-bridge.py` (poll loop, steady heartbeat, SIGTERM handling,
localhost-only HTTP control server) + `docker/omp-bridge/bridge.py` (headless subprocess,
streaming NDJSON reducer, out-of-band wall-clock/idle watchdog, mc-cli lifecycle).

Flow per dispatch:

```
GET /api/v1/agent/me/poll  (CLAIM: sets dispatched_at/ack_at + in_progress)
  state=new_task →
    write /tmp/mc-context.env   (TASK_ID / BOARD_ID / X_DISPATCH_ATTEMPT_ID)
    mc ack <task>               (protects against 10-min ACK-timeout redispatch)
    session_id = uuid4()        (round 1: new named grok session)
    grok --prompt-file <p> --output-format streaming-json --cwd <workspace>
         --permission-mode acceptEdits --session-id <uuid>
    reduce NDJSON:
      thought → count; text → final_text; end → stopReason + sessionId
      (every line refreshes liveness — watchdog kills on wall-clock/idle timeout)
    map_lifecycle(outcome):
      EndTurn + exit 0 + no error → mc finish --review
      otherwise (watchdog / no end / error / non-EndTurn / exit≠0) → mc blocked
    remember sessionId from the end event (follow-up comments → grok -r <sessionId>)
```

**Bridge-driven lifecycle (not LLM-driven):** Because grok is headless, it cannot be trusted
to reliably bring every run into a terminal state. The bridge owns
`ack`/`finish`/`blocked` deterministically (omp model: **always terminal, never silently in_progress**).
The grok agent itself registers deliverables/comments via the copied `mc` CLI (mc-context.env
contract) — the dispatch prompt explicitly instructs it **not** to call `mc done`/`finish` itself.

**Session continuity per task:** `_task_sessions[task_id]` remembers the grok `sessionId`.
Follow-up comments on an already dispatched task resume the same conversation via `grok -r`.

**Robustness:** out-of-band reader thread + wall-clock (`GROK_TASK_DEADLINE`, 1800s) and
no-progress watchdog (`GROK_IDLE_TIMEOUT`, 300s); SIGTERM → clean exit 0 (launchd `KeepAlive`
does not restart on an intentional stop); crash → `[fatal]` + `SystemExit(1)`; `POST /stop` sets
a cancel event, `POST /restart` clears the session cache. Port **18795** (hermes 18794,
free-code 18792/18793), bind **127.0.0.1** only.

### 2. `GrokAdapter` (`host_harness_adapter.py`)

`harness="grok"`, `protocol="grok"`. `build_agent_env` renders **no** provider env — only
`MC_AGENT_TOKEN`/`MC_BASE_URL`/`HOME`/`PATH` (via `build_grok_agent_env` in `agent_bootstrap.py`).
`bootstrap` delegates to `bootstrap_grok_agent`. `reload` uses the generic
`_host_agent_lifecycle(agent,"restart")` path (launchctl kickstart of the grok-bridge plist) — not
the Hermes bridge HTTP special case, because grok has no persistent session: a bridge restart
re-sources `agent.env` for the next dispatch, which **is** the reload.

`sync_host_agent_model` becomes protocol-aware: for protocol-fixed harnesses (grok) it is a
no-op — there are no `OPENAI_*` to sync, and `build_runtime_env` would otherwise wrongly derive
`OPENAI_BASE_URL`/`OPENAI_MODEL` from the display anchor for a `grok` runtime.

### 3. Protocol classification (`harness_compat.py`) — the minimal consistent solution

Grok is **protocol-fixed**: the CLI cannot be pointed at an OpenAI/Anthropic endpoint.
Instead of building a runtime-less special path, grok gets its own wire protocol:

- `HARNESS_PROTOCOLS["grok"] = {"grok"}` (host-only, like hermes — **not** in `HARNESSES`, so
  not in the cli-bridge switch matrix).
- `runtime_protocol()` classifies `runtime_type=="grok"` as `"grok"`.
- Seed runtime `grok-cloud` (`runtime_type:"grok"`, endpoint `cli-chat-proxy.grok.com`,
  `model:"grok-4.5"`, `single_instance:true`) in `backend/config/runtimes.json`.

This way grok goes through the **same** `is_compatible()` gate as every other host harness: a
grok agent only binds `grok-cloud`, any openai/anthropic runtime is a clean 422. The
runtime endpoint/model are a pure display anchor (analogous to the cosmetic ollama-cloud binding
from ADR-064) — grok reads its model from its own cloud session.

### 4. Provisioning

The ADR-064 dispatch (`routers/agents.py`) stays untouched: `get_adapter("grok")` +
`is_compatible()` suffice. `bootstrap_grok_agent` mirrors `bootstrap_hermes_agent` (token,
`agent.env` mode 600, config/workspace/logs dirs, launchctl `com.mc.grok-bridge.plist`,
MC dev board auto-assign, vault token rotation, `agent.grok_provisioned` event) — return shape
identical, `tmux_session=None` (headless). `_HOST_AGENT_PLISTS["grok"]` points to the plist.

## Alternatives

- **grok as another Hermes-style tmux TUI model.** Rejected — grok build is not a
  persistent TUI worker that you feed with `send-keys`; the headless `-p`/`streaming-json` path
  is the native, more robust way (deterministic lifecycle, watchdog works).
- **Runtime-less special path (grok needs no runtime binding).** Rejected — it would weaken the
  ADR-064 dispatch (`agent.runtime_id` mandatory, `is_compatible()` gate). Its own
  `"grok"` protocol + display-anchor runtime keeps grok in the **same** generic gate, without
  special cases in provisioning.
- **LLM-driven lifecycle (grok calls `mc done` itself, like Hermes).** Rejected as a
  terminal guarantee — a headless one-shot run that crashes/times out would leave behind
  a silently hanging `in_progress` task. The bridge owns the end state (omp principle); grok
  only registers deliverables/comments.
- **Inject provider env (`OPENAI_*`/`ANTHROPIC_*`).** Impossible/pointless — grok configures
  its provider not via env but via its own OAuth session.

## Consequences

### Positive

- **Second host harness without a hardcoded branch** — ADR-064 holds, the adapter registry entry +
  bootstrap + a protocol tag suffice; `routers/agents.py`/`runtime_propagation`/`switch` stay
  untouched.
- **Marginal cost 0** — runs on the operator's X Premium+ subscription, no API key, no local GPU.
- **Deterministic, hang-safe lifecycle** — wall-clock/idle watchdog + bridge-driven
  finish/blocked; a run always reaches a terminal state.
- **The generic pattern is verified on a structurally different harness** (headless instead of
  TUI, own cloud instead of vLLM) — the open point from ADR-064 §Negative is thereby addressed.

### Negative

- **New protocol tag `"grok"`** in the compat matrix — compatible exclusively with itself.
  Clean, but the matrix grows by one entry per proprietary cloud CLI.
- **Display-anchor runtime remains cosmetic** — `grok-cloud` endpoint/model are not read;
  the same "two truths" footnote as with hermes/ollama-cloud (ADR-064 §Negative).
- **No live provisioning in this round** — adapter/bridge/tests are built and green, but the
  actual `POST /provision` against the host (launchctl, real grok run, subscription rate limits)
  remains the operator's gate. The grok binary was only smoke-checked read-only (`grok --help`).
- **Session cache is process-local** — a bridge restart loses the `-r` resume capability for
  running tasks (follow-up comments then start cold via the next full dispatch). Acceptable;
  persistence would be overkill for v1.

## References

- Affected files:
  - `scripts/grok-bridge.py` (new)
  - `backend/app/services/host_harness_adapter.py` (`GrokAdapter`, `sync_host_agent_model` guard)
  - `backend/app/services/agent_bootstrap.py` (`build_grok_agent_env`, `bootstrap_grok_agent`,
    `GROK_PLIST_PATH_REL`)
  - `backend/app/services/harness_compat.py` (`HARNESS_PROTOCOLS["grok"]`, `runtime_protocol`)
  - `backend/app/routers/cli_terminal.py` (`_HOST_AGENT_PLISTS["grok"]`)
  - `backend/config/runtimes.json` (`grok-cloud` seed)
  - `docker/grok/com.mc.grok-bridge.plist` (new)
  - Tests: `backend/tests/test_grok_bridge.py`, `test_grok_provisioning.py`,
    `test_host_harness_adapter.py` (grok cases)
- Related ADRs: **ADR-064** (HostHarnessAdapter — the pattern grok applies),
  **ADR-056** (harness/provider decoupling — `is_compatible()`/`protocol`), **ADR-049/045**
  (omp headless/native — model for streaming-NDJSON reduce + mc-cli lifecycle),
  **ADR-029** (Hermes host-side worker — bootstrap/launchd model).
- External sources: xAI Grok Build CLI v0.2.93 (`brew install --cask grok-build`).
