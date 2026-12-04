# ADR-080 — Heartbeat control channel: interrupt running omp turns externally (Kind.INTERRUPTED)

**Status:** Accepted
**Date:** 2026-09-07
**Scope:** Backend/Dispatch + Infra/Runtime (omp-bridge)

_Translated from German 2026-12; content unchanged._

## Context

A running omp turn could not be interrupted from outside. The stop button,
`mc blocked` from a lead, and blocker/handoff comments are only delivered at
turn boundaries (`serve_loop` -> `_deliver_at_boundary`); during
`_observe_native_turn` the loop blocks. Incident 07.09.: 16+ minutes.
The heartbeat (every 30 s, daemon thread) is the only open channel
in the middle of a turn — until now its response was discarded.

Live probe (isolated test omp instance, omp v18.1.10):
- `Escape` in the middle of a tool -> immediately `turn_end stopReason=aborted`
  ("Interrupted by user") + `agent_end` in the HOOK-SIGNAL, the process keeps living.
- `C-c` in the middle of a tool -> ineffective (only the tool PTY).
- No rpc/abort endpoint in the CLI (`--mode=rpc` = output format,
  `omp acp` = separate process).

## Decision

The heartbeat response becomes a control channel. `POST /agent/me/heartbeat`
optionally returns `control = {"interrupt": "hard"|"soft", "reason": str}`:

- `hard` — `run_control == "stopped"` OR task `blocked` by a
  third party (the newest blocker/handoff comment of the block episode
  not authored by the agent itself).
- `soft` — unread blocker/handoff comments beyond the agent's
  comment cursor.
- Both at the same time -> `hard`. Response without `control` = legacy.

From this the bridge (`start_heartbeater` `_on_control`) sets a
thread-safe `InterruptState`; `_observe_native_turn` checks it in every
round and on a signal runs the abort ladder: (1) protocol abort
does not apply (no channel), (2) `Escape` + wait `OMP_INTERRUPT_GRACE`
(default 20 s) for the HOOK-SIGNAL — never reading the pane, (3) `C-c`, same
wait, (4) existing watchdog kill + relaunch. New exit
`Kind.INTERRUPTED`: `decide_lifecycle` -> `halted_interrupted` — no
retry, no escalation, no `mc finish`, no "omp abort (hang)".
Afterwards idle -> poll -> `stopped`/`blocked` -> nudge. `soft` delivers
the nudge at the turn boundary and continues in the same session context.

## Alternatives

- **Pane scraping of the stop state** → Rejected: the HOOK-SIGNAL is the
  sole source of truth (ADR-049); pane text cannot be parsed
  stably and the contract forbids reading the pane while waiting for `turn_end`.
- **New backend endpoint `POST .../interrupt`** → Rejected: guardrail
  "no new endpoints"; the heartbeat is already the open channel.
- **Only watchdog kill without a ladder** → Rejected: SIGKILL loses the
  session; `Escape` ends the turn cleanly and the process keeps living
  (the session ID is preserved for the `soft` continuation).
- **Inject a signal into the session via tmux send-keys** (chat message
  "STOP") → Rejected: depends on the composer state, not deterministic,
  and the agent could ignore it / not read it in the middle of a tool.

## Consequences

### Positive
- Running turns end in practice in < 45 s on stop (heartbeat interval
  + grace instead of waiting for the runtime to finish).
- Sabotage-safe: backend without the `control` field -> the bridge behaves
  byte-identically to today (legacy path tested).
- `Kind.INTERRUPTED` is never `abort_hang`: no false retry, no
  blocker escalation, no false alarm in the thread.
- poll.sh agents (claude-code) remain unchanged.

### Negative
- Interrupts arrive with up to one heartbeat interval (30 s) of delay.
- With a hanging TUI the ladder can take up to ~2x grace + watchdog
  (Escape -> C-c -> kill).
- New coupling between backend response <-> bridge callback (covered by a schema field
  and tests on both sides: `test_heartbeat_control.py`,
  `tests/test_interrupt.py`).
