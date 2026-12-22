# ADR-068 — Grok bridge v2: TUI paste model (fleet-uniform, no `-p`)

**Status:** Accepted
**Date:** 2026-07-11
**Scope:** Infra/Host-Bridge, Backend/Provisioning, Backend/Runtime
**Supersedes (delivery model only):** ADR-066 §1 (headless subprocess delivery)

_Translated from German 2026-12; content unchanged._

> **Note (2026-12-22) — [ADR-117](117-chat-core.md) §9.** One exception to
> the fleet-wide rule below: for **chats**, the unmodified Claude Code may
> run in its structured non-interactive mode, under the operator's condition
> that only the normal subscription pays — enforced by four guards (start
> check, clean environment, stop instead of paid extra usage, re-check at
> every update). The cost reason of this ADR is what the condition protects.
> Everything else stays: task delivery, the other harnesses of this ADR and
> automatic heads (PRINCIPLES §8 rule 10) are unchanged.

> **067** is reserved by the wizard session for the launchctl host helper; this
> ADR is **068**.

## Context

ADR-066 integrated grok as a host-side harness and chose a **headless**
delivery model: per dispatch a one-shot `grok -p --output-format
streaming-json` subprocess, whose NDJSON stream the bridge reduces, with the
**bridge** owning the lifecycle (`ack`/`finish`/`blocked`).

The operator then set a **hard, fleet-wide rule**: the CLI print mode `-p`
(headless single-turn) is **forbidden**. Two reasons:

1. **Cost** — with Claude Code, print mode causes extra costs; the operator does not want
   this class of calls anywhere in the fleet.
2. **Uniformity** — every other agent (claude-cli via poll.sh, Hermes via
   hermes-bridge) runs as a **persistent interactive TUI** into which dispatches
   are pasted and which drives its MC lifecycle **itself**. A special delivery
   only for grok breaks this pattern.

The headless grok-bridge v1 built yesterday was therefore shut down.

## Decision

The grok delivery model is switched to the **Hermes/poll.sh pattern** (paste
model). ADR-066 otherwise remains valid — **only §1 (delivery)** is replaced;
the adapter (`GrokAdapter`), the protocol classification (`HARNESS_PROTOCOLS["grok"]`), the
display-anchor runtime `grok-cloud` and the provisioning dispatch stay unchanged.

### 1. `scripts/grok-bridge.py` — persistent TUI + poll→paste

A **single** `grok` TUI runs in a tmux session (`grok`, slug convention),
started as `grok --no-alt-screen --permission-mode acceptEdits` in the task workspace
(`~/.mc/workspaces/grok`). The bridge:

```
GET /api/v1/agent/me/poll  (CLAIM)
  state=new_task →
    deliver_task_context(task):  /tmp/mc-context.env  (TASK_ID/BOARD_ID/ATTEMPT_ID)
                                 + tmux set-environment (belt-and-suspenders)
    paste_and_submit(build_dispatch_prompt(task))   # load-buffer → paste-buffer
                                                     # → bracketed-paste-end → Enter
    _mark_active(task)  # arm the no-progress watchdog
  idle/cancelled/stopped → clear dedup cache + active-task tracking
```

- **No `-p`, no `--prompt-file`, no streaming-json** — anywhere. `grok` runs
  exclusively as an interactive TUI.
- **Agent-driven lifecycle** (reversal of ADR-066): the grok agent calls
  `mc ack` (immediately), `mc comment progress`, `mc deliverable` **itself** and closes
  **itself** via `mc finish --review` / `mc blocked` — exactly like every claude/hermes
  host agent. The **bridge no longer closes tasks**. The `mc` CLI reads its
  context from `/tmp/mc-context.env` (`from_env`, file wins), which the bridge writes
  **before** every paste.
- **Session autostart** — if the tmux session is missing, the bridge starts it itself
  (`tmux new-session -d -s grok -c <workspace> 'grok --no-alt-screen …'`) and waits
  via pane capture for the prompt glyph `❯` (`wait_for_agent_healthy`).
- **No-progress watchdog** (mandatory instead of a lifecycle timeout, because the agent
  owns the final state): a thread periodically compares the pane capture; if it does
  not change for `GROK_NUDGE_IDLE_TIMEOUT` (300s) while a task is active,
  the bridge pastes a **nudge** (reminder of `mc finish`/`mc blocked`),
  capped at `GROK_NUDGE_MAX` (2). The watchdog **never blocks/finishes** by itself —
  it only un-sticks a silently hanging turn, so nothing stays invisibly in_progress.
- **Dedup** via `(task_id, attempt_id)` — `/me/poll` returns `state=new_task` until the
  agent calls `mc ack`, so it re-pastes only on a new task **or** a new attempt ID
  (poll.sh pattern).
- **Heartbeat** only while the tmux session is running (the session **is** the liveness
  source → a dead session correctly goes stale after 90s). SIGTERM → clean exit 0
  (launchd `KeepAlive` does not restart on an intentional stop); crash → `[fatal]` +
  `SystemExit(1)`. Port **18795**, bind **127.0.0.1** only.
- **HTTP control:** `GET /health` (+`session`/`tmux_running`), `POST /start`
  (bring the session up), `POST /restart` (kill+restart → re-sources `agent.env`),
  `POST /stop` (Escape into the TUI, does not kill the session).

### 2. The sessions page mounts the grok terminal

`bootstrap_grok_agent` now returns `tmux_session="grok"` (no longer `None`),
and `cli_terminal._HOST_AGENT_TMUX_TARGETS["grok"] = {session:"grok", socket:<user-
default>}` — so the sessions page mounts the grok terminal via the same
host-pty path as Hermes. (Before, grok was headless and had no mountable
session.)

### 3. What stays valid from ADR-066

Adapter/protocol/runtime/provisioning dispatch are **unchanged**: `GrokAdapter`
(`harness="grok"`, `protocol="grok"`, MC_* env only), `HARNESS_PROTOCOLS["grok"]={"grok"}`,
seed runtime `grok-cloud` as display anchor, the `is_compatible()` gate, `reload` =
launchctl kickstart of `com.mc.grok-bridge.plist`. **Only** how a
dispatch is delivered and who owns the lifecycle changes.

## Alternatives

- **Keep v1 headless.** Rejected — violates the operator's fleet-wide `-p` ban
  (cost + uniformity).
- **The bridge keeps the lifecycle in the TUI model too** (turn-end detection via hook like
  omp-native). Rejected for v1 — grok build has (as of v0.2.93) no stable
  turn-end hook that we could tap like omp; the poll.sh pattern (agent calls `mc`
  itself + watchdog nudge) is proven and fleet-uniform. If grok later offers a
  turn-end hook, deterministic lifecycle detection is an additive
  upgrade.

## Consequences

### Positive

- **Fleet-uniform** — grok delivers/lives exactly like claude/hermes; no special delivery,
  no forbidden `-p`.
- **Mountable terminal** — the grok TUI is visible and operable on the sessions page
  (before: headless/blind).
- **Hang-safe without a bridge lifecycle** — the no-progress nudge un-sticks silent
  turns; the agent owns the clean final state as everywhere else.

### Negative

- **The lifecycle guarantee is now agent-driven** — an agent that calls neither `mc finish`
  nor `mc blocked` and yet shows pane activity can in principle stay
  in_progress longer than in the deterministic v1 model. Mitigation: the
  dispatch prompt is explicit + the watchdog nudge; the whole poll.sh fleet
  carries the same residual risk.
- **No live provisioning in this round** — bridge/tests are built and green, the
  real `POST /provision` + a full grok run against the subscription remain the operator's gate
  (sparing the rate limit; just a single manual smoke).

## References

- Affected files:
  - `scripts/grok-bridge.py` (v2, TUI paste model — subprocess/reducer paths removed)
  - `backend/app/services/agent_bootstrap.py` (`GROK_TMUX_SESSION`, `tmux_session="grok"`)
  - `backend/app/routers/cli_terminal.py` (`_HOST_AGENT_TMUX_TARGETS["grok"]`)
  - `docker/grok/com.mc.grok-bridge.plist` (comment: TUI model)
  - Tests: `backend/tests/test_grok_bridge.py` (paste mechanics, autostart, watchdog),
    `test_grok_provisioning.py` (`tmux_session=="grok"`)
- Related ADRs: **ADR-066** (grok host harness — supersedes only the delivery model),
  **ADR-029** (Hermes host-side tmux worker — delivery model), **ADR-049** (omp
  native TUI — pane capture/ready pattern), **ADR-064** (HostHarnessAdapter — stays).
- External sources: xAI Grok Build CLI v0.2.93 (`grok --help`: `--no-alt-screen`,
  `--permission-mode`, `--minimal`).

## Addendum (2026-07-11) — Host-agent DX: deliverables root + reflection contract

Grok was the first agent to work live in the v2 TUI paste model (see above) and in doing so uncovered
two gaps that affect all host-runtime agents (Hermes, Grok — launchd, no
Docker), because they are not injected with a SOUL.md/Operating Card like
cli-bridge agents:

1. **`/deliverables/<task_id>/` is not writable on the host** (root filesystem
   read-only). `mc deliverable` (`scripts/mc-cli/mc_cli/commands.py::_cmd_deliverable`)
   now detects at runtime whether `/deliverables` exists as a directory (container)
   or not (host) and, in the latter case, redirects the root to
   `~/.mc/deliverables/<task_id>/` — the backend already accepts this prefix
   (`backend/app/services/deliverable_paths.py::accepted_path_prefixes`), and
   docker-compose mounts `${HOME}/.mc` 1:1 into the backend container so that host-path
   deliverables remain servable.
2. **Reflection contract unknown until the 400.** `mc finish --review`/`mc done`
   first requires a `comment_type=reflection` with the 4 exact headers
   (`app/constants.py::REFLECTION_REQUIRED_FIELDS`, enforced in
   `work_context.enforce_reflection_before_close`). cli-bridge agents learn this from
   SOUL.md/Operating Card; host agents get neither and so far only
   stumbled over the 400 error. `backend/app/services/dispatch_message_builder.py`
   (`worker_approach` section) now appends a short reflection-contract block for
   `agent.agent_runtime == "host"` (fields/threshold imported, never hardcoded) —
   cli-bridge agents do NOT get it (the dispatch char budget is tight, SOUL.md already covers
   them).

Affected files (fix): `scripts/mc-cli/mc_cli/commands.py`,
`backend/app/services/dispatch_message_builder.py`. Tests:
`scripts/mc-cli/tests/test_deliverable_paths.py`,
`backend/tests/test_dispatch_message_slim.py`.

## Addendum (2026-07-12) — Session reset on a real task switch

**Gap:** The v2 rebuild to persistent TUIs took over only the *paste* model from the
poll.sh pattern, not the `/clear`-on-task-switch. As a result the grok and
hermes bridges violated the centrally documented dispatch semantics (`dispatch.py:8-18`:
dispatch = new task ⇒ fresh context) — every new task landed in the
accumulated conversation of the previous one (observed live: Hermes at 30% context fill
across tasks; v1 headless got fresh context implicitly for free, v2 lost the
property unnoticed).

**Decision (operator, 2026-07-12):** Reset **only on a real task switch** —
`new task_id ≠ last dispatched task_id`. Explicitly **no** reset on
revision/`request_changes`/re-dispatch of the **same** task (new `dispatch_attempt_id`,
same `task_id`): the agent keeps its working context there. No reset without a
known predecessor task (fail-safe after a first install).

**Mechanics:**

- **grok:** `/new` as literal keys + raw CR (`send-keys -H 0d`, poll.sh bug
  2026-05-15: LF is swallowed by raw-mode ptys), then a ready-glyph poll before the
  task paste. Verified live: immediate session rotate, no worktree picker
  (workspace is not a git repo). Override: `GROK_RESET_COMMAND`.
- **hermes:** `/new now` via `_send_to_tmux` — the inline skip token `now`
  (hermes-agent `cli.py::_split_destructive_skip`) bypasses the confirm modal for
  destructive slash commands non-interactively. Settle sleep before the paste.
  Overrides: `HERMES_RESET_COMMAND`, `HERMES_RESET_SETTLE_SECONDS`.
- **Persistence:** The last dispatched task_id lives as a file
  (`…/logs/last-task-id`) on disk — a bridge restart does not wipe the
  switch detection (the in-memory dedup cache does). Same-task redelivery
  after a restart therefore pastes again without a reset (existing behaviour, now
  explicitly context-preserving).

Affected files: `scripts/grok-bridge.py`, `scripts/hermes-bridge.py`. Tests:
`backend/tests/test_grok_bridge.py`, `backend/tests/test_hermes_bridge.py`
(decision table, persistence, submit mechanics, order reset→context→paste,
same-task no-reset).
