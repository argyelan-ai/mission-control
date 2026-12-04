# Harness Development Ring — what a harness must be able to do

The operator's requirement (2026-09-16, binding): *"all agents, whatever
kind, whichever harness or host or container, should work exactly as before
after a switch. We have to prove that after the rebuild"* and *"naturally we
have to extend our MC development ring accordingly, so we know what to do when
we want to integrate a new harness."*

This file is the handbook for that; the guard is
`backend/tests/test_harness_dev_ring.py` (two directions, see there).

> **Where the declarations live (since 2026-11-02):** in the `ring` section of
> [`docs/harness-matrix.json`](harness-matrix.json) — the one source that also
> renders the per-harness overview [**harness-matrix.md**](harness-matrix.md)
> (`python3 tools/render-harness-matrix.py`, guard
> `backend/tests/test_harness_matrix.py`). Status words are English there:
> `yes` = `da`, `no` = `fehlt-bewusst`, `open` = `offen`.

## The Population — Counted, Not Estimated

**Layer A — mechanical dispatch level** (5). What the system does to an agent
before it can say a word:

| # | Capability | Proof anchor |
|---|-----------|--------------|
| 1 | dispatch-prompt | Prompt reaches the turn boundary (poll.sh paste/nudge; omp: bridge wrap_prompt, bridge.py:1140) |
| 2 | ack-transition | Backend sees in_progress (agent_heartbeat, agent_scoped.py:326) |
| 3 | turn-signal | Turn-signal file is honoured at the turn boundary (poll.sh:180; settings_extras per harness, harness_compat.py:296) |
| 4 | term-int-survival | TERM/INT traps clean up (poll.sh:1615-1616) |
| 5 | heartbeat-context | Heartbeat carries context_pct (bridge `_build_heartbeat_payload`; #606/#609) |

**Layer B — task contract** (17). IDs: `cli-ack`, `cli-comment`,
`cli-checklist`, `cli-deliverable`, `cli-finish`, `cli-ask`, `cli-inbox`,
`cli-msg-thread`, `cli-memory`, `cli-vault`, `cli-review`, `cli-park`,
`cli-worker-restart`, `cli-task-state`, `cli-delegate`, `cli-docs`,
`deliverable-get` (counted as part of cli-deliverable, its own ID for the
read path). Layer C IDs: `ssh-push`, `container-place`.

Details: the `mc` verbs without which a task cycle
does not run through — counted as the 45 CommandSpecs in
`scripts/mc-cli/mc_cli/commands.py`, condensed here into the 17
task-critical groups (ack, comment, checklist, deliverable,
deliverable-get, finish+reflection, ask/question, inbox, msg/thread, memory,
vault×2, review verbs, park/hold, worker-restart, status verbs, delegate,
docs). The backend counter-guard is `test_mc_cli_endpoints.py`
(MUST_HAVE_CLI_ENDPOINTS ↔ SKIP_CLI with a reason).

**Layer C — place** (2). ssh-push (working rule 15: commit locally, let SSH
do the push — the workflow-scope block applies only to HTTPS) and
container-place (mc-<harness>-agent image or host adapter in
HOST_ADAPTERS, host_harness_adapter.py:446-454).

**Total: 24 capabilities per (harness, place) cell** — 5 mechanical + 17
task contract + 2 place; `deliverable-get` is guarded as its own ID
(rework 2026-09-16, reviewer finding: miscount of 23 corrected). Six
harnesses (HARNESS_CAPABILITIES, harness_compat.py:296-337) × two places =
12 cells, **288 unique statements** (the 28 duplicate rows of the first
version were removed — `_decl()` takes the first row, so an edit to a
second copy could have been silently ineffective). The guard recounts the
columns — "I like it" is not an argument there, only
`yes`/`no`/`open` (formerly `da`/`fehlt-bewusst`/`offen`) + proof.

**Registries are guarded together** (rework 2026-09-16): a harness that
appears only in `HARNESSES` (runtimes.py iterates the cli-bridge matrix over
it) or only in `HOST_ADAPTERS`, without being in `HARNESS_CAPABILITIES`,
turns `test_harness_registries_stay_in_sync` red. The only exception:
`jarvis` (voice worker, no task loop — reason noted in the test). The
ssh-push claim is derived from the **tracked** marker
`docs/credential-scope-notes.md`; if it is missing or reverses the
claim, the test turns red instead of silently green (rework: vacuous-in-CI
closed).

## Matrix (current state)

The seed table that stood here (claude/container only) is replaced by the
generated overview **[harness-matrix.md](harness-matrix.md)**: one column per
harness, a dev-ring score per place, and the capability groups around it
(runtime, task loop, MC chat, cross-harness comms, extensions, operations).
Edit `docs/harness-matrix.json`, never the generated file.

`no` vs `open`: a `no` carries `since` + `recheck` and is **re-derived on every
run** by direction 2 of the guard (container place against
`compose_renderer.HARNESS_IMAGES`, host place against `HOST_ADAPTERS`, the
scope claim against the credential marker). An `open` is a counted gap —
visible, never a mock proof.

## New Harness — The Steps, Each With Proof

0. **Required reads:** skill `mc-cli-onboarding` (adapter contract,
   signal hierarchy, §7a answer proof) — this file supplements it, it
   replaces nothing.
1. **Registry entries:** HARNESS_CAPABILITIES + (host) HOST_ADAPTERS or
   (container) image. → The guard turns **red immediately** (direction 1) and
   lists the missing statements. That is the work list — the statements
   belong in `docs/harness-matrix.json` (ring + new matrix column), then
   `python3 tools/render-harness-matrix.py`.
2. **Layer A mechanical:** turn boundary + signals + heartbeat (adapter or
   poll.sh wiring). Proof per stage: signal fires in the container,
   detect_turn_state switches, ACK chain (§7a: dispatch→ACK→answer, no
   trusting the config).
3. **Layer B task cycle:** install the `mc` CLI in the image/host path
   (mc-agent-base/mc-cli), then a **measurement run**: task `inbox` → marker message →
   literal quoting → cursor/ack disk-verified → deliverable inline
   + file → checklist done → finish with reflection → status done. Only when
   all 17 layer B verbs have run on the real agent is the cell `yes`.
4. **Layer C place:** container: image build + bind mounts; host:
   entrypoint + plist + env dir. Check the ssh-push capability per place and declare it as
   `yes`/`no`+since+recheck.
5. **Fleet proof (the operator's first sentence):** after the rebuild, the same task cycle on the
   moved agent — "works as before" is the 7a run against
   the full layer B list, not just "answers".

## Why a Guard Instead of a Doc

This doc explains; the guard (`test_harness_dev_ring.py`) counts.
Direction 1 prevents silent additions, direction 2 prevents rotting
exceptions (the Claude auto-memory finding, task 67792587: 113/113 notes
only on the harness side, is exactly the class of gap that a list
checked only forwards would never have seen). The registry test
`test_host_harness_catalog.py` (HARNESSES ⊆ HOST_ADAPTERS) remains —
this guard checks the **statements**, not just existence.
