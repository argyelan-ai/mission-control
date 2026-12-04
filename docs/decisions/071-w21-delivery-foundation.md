# ADR-071 — W2.1 Delivery Foundation: native turn signals, pull-based delivery, adapter TCK

**Status:** Accepted
**Date:** 2026-07-22
**Scope:** Infra/Runtime · Backend/Dispatch · Backend/Tests

_Translated from German 2026-12; content unchanged._

## Context

Delivery to CLI-bridge agents hung on two fragile pillars: (1) turn detection
(idle/working/crashed) read only `tmux capture-pane` and parsed prompt
glyphs/spinners, (2) nudges/recovery were partly pushed. When claude-cli 2.1
was released, it broke **all** scraping heuristics at the same time — NBSP
prompt (U+00A0), new spinners, collapse chips, removed box glyphs — and caused
6 prod bugs that were patched live on the running fleet (measurement run
2026-07-20). There was no mechanism to check a CLI update *before* the rollout:
every new or updated CLI was flying blind.

Requirements: (a) turn detection should no longer depend on pane scraping
alone; (b) delivery should be pull-based and idempotent; (c) a new/updated CLI
must be quick and safe to connect, with a regression net that shows the next
CLI break as a red test instead of a broken fleet.

## Decision

A three-stage "Delivery Foundation", all behind the existing bridge mechanics,
byte-identical fleet:

- **Phase A — native turn signals.** claude-code hooks (`UserPromptSubmit`/`Stop`)
  append `<epoch> submit|stop` to `~/.turn-signal`. `detect_turn_state` reads
  this file first (`TURN_SIGNAL_MODE=auto`) and falls back to pane scraping only
  when the file is missing/stale. Scraping stays a MANDATORY fallback, because
  `Stop` does not fire on interrupt (Esc) and mid-turn API crash — `crashed`
  stays scrape-authoritative.
- **Phase B — pull-based delivery.** `mc inbox` nudge + pull delivery: the
  agent pulls dispatches/nudges via the poll path instead of having them pushed.
- **Phase C — adapter contract + golden-fixture TCK.** A 4-function contract
  (`detect_turn_state` / `paste_and_submit` / `verify_paste` / `detect_pane_ui`)
  with a signal hierarchy (1. native signal/hook → 2. structured output
  → 3. pane scraping + fixtures). Real pane snapshots per CLI under
  `backend/tests/fixtures/panes/<cli>/` pin the scraping layer; the
  parametrized conformance suite `backend/tests/test_adapter_tck.py` runs
  automatically for **every** fixture directory (new CLI = add fixtures, the
  suite runs along). A recorder `tools/record-pane-fixtures.sh` records the
  fixtures live from running containers. A byte-identity guard prevents drift
  of the two hand-maintained lib copies. Full contract + onboarding checklist:
  `docs/adapters.md`.

## Alternatives

- **Only harden scraping (no signal):** every CLI version would still have had
  to be patched live — exactly the pain we are removing. Rejected.
- **Keep push-only delivery:** no at-least-once, no idempotence, race-prone on
  session reset. Rejected in favour of pull.
- **Signal instead of scraping (replace scraping entirely):** impossible —
  `Stop` does not fire on interrupt/crash. Scraping stays a fallback, not a
  replacement.
- **TCK against synthetic pane strings (no live recording):** this is exactly
  what missed the 2.1 breaks (the tests did not know the new glyphs). Real,
  recorded golden fixtures are the core of the value. Rejected.

## Consequences

### Positive
- Turn detection is deterministic in the normal case (hook signal), no longer
  guessing at the pane.
- A CLI update is checked against real golden fixtures before it hits the fleet
  — the next break is a red test.
- Connecting a new CLI = recording fixtures; the TCK parametrizes itself.
- The byte-identity guard catches split-brain of the two hand-maintained lib
  copies.

### Negative
- Two lib copies stay hand-maintained (build-agent-images.sh only syncs poll.sh)
  — the guard mitigates but does not remove the double maintenance.
- The TCK immediately uncovered a real scraping gap: claude-cli 2.1.x renders
  the input box with a bare `❯` even mid-turn, so the idle check in scrape mode
  classifies an active turn as `idle`. In production this is masked by the
  Phase A signal. Encoded as `xfail(strict)` (`claude/working`) — the fix
  belongs in `turn-state.sh` (outside the TCK scope). When fixed, the xfail
  flips to XPASS and forces removal of the entry.
- `detect_pane_ui` cannot distinguish claude 2.1.x and openclaude in bare panes
  (no box glyphs any more) — `PANE_UI_OVERRIDE` (baked into the image) stays
  the reliable path; the TCK tests both (heuristic golden + override).

## References

- Affected files: `docker/mc-agent-base/lib/turn-state.sh`,
  `docker/mc-claude-agent/lib/turn-state.sh`, `docker/*/lib/ui-detect.sh`,
  `docker/*/lib/paste-verify.sh`, `docker/shared/poll.sh`,
  `tools/record-pane-fixtures.sh`, `backend/tests/test_adapter_tck.py`,
  `backend/tests/fixtures/panes/`, `docs/adapters.md`
- Commits: Phase A `e2a02dbf`, Phase B `3a9be6be`
- Related ADRs: ADR-064 (host harness adapter), ADR-068 (Grok TUI paste model)
- Context: interaction model 2.0 / comm_v2 measurement run 2026-07-20
