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
   Then walk the [integration checklist](#integration-checklist--new-harness-or-new-mode)
   below — it also applies when an existing harness gets a new mode.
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

## Integration checklist — new harness or new mode

Use this when a harness enters MC **or** an existing one gets a new mode (chat
over ACP, a further-chat runner, a host place, a sealed place). The steps above
prove the task loop; this list catches what the task loop does not see.
Trigger incident (2026-12-18): an omp agent with its operating card on got
**no** MC instructions in chats — the card was only prepended to task prompts,
`omp acp` started without a system-prompt option, and the skill-install rule
lived only in TOOLS.md. The agent installed a third-party skill by hand.

Rules for every line: prove it with a **probe on the real process** (canary,
answer, file on disk), never by reading config. Record the result as a matrix
cell (row id in the last column) with `path:line` or `live:YYYY-MM-DD …`; what
you could not prove stays `open`. Evidence pointers below are `file:line`
(verified on origin/main 2026-12-18) or say *assumed*.

### 1. Instruction files at start — per mode (matrix `instructions-task`, `instructions-chat`)

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 1.1 | List the modes the harness runs in: task, chat (own + further), comms nudge, resume, compaction | write them down before wiring; each needs its own answer to 1.2–1.6 | `docker/omp-bridge/bridge.py:1204-1222` (task vs. nudge differ) |
| 1.2 | Which files reach the model: CARD.md (else SOUL.md), TOOLS.md, USER.md, skills | name them per mode; TOOLS/USER are read by tool only on claude-type launchers | `docker/mc-claude-agent/start-claude.sh:29-31` |
| 1.3 | Mechanism: system-prompt flag (best) > harness discovery file (AGENTS.md) > prepended prompt text (last resort) | read the launcher / ACP command line, then `<cli> --help` for a prompt flag; do not trust code comments ("no such flag" was wrong) | flag: `docker/mc-claude-agent/start-claude.sh:168-173`; discovery: `docker/mc-kimi-agent/start-kimi.sh:34-39`; prepend: `docker/omp-bridge/bridge.py:3489`; `omp --help` lists `--append-system-prompt` (live 2026-12-18) |
| 1.4 | Proof by canary, per mode | put a canary rule in the card, start a FRESH task and a FRESH chat, ask for the canary; control run without it must not know it | pattern: `docker/mc-sealed/omp/acp_probe.py` (probe reads the real system message) |
| 1.5 | Resume and compaction keep the rules | resume a session and force a compaction, then ask for the canary again; prepended text can be compacted away (*assumed*) | claude resume keeps a prompt snapshot: `backend/app/services/claude_chat_runner.py:22-37` |
| 1.6 | No doubling | count the card in the real system message + first user turn: exactly once (flag AND prepend = twice) | nudges skip the card on purpose: `docker/omp-bridge/bridge.py:3678-3689` |
| 1.7 | Own discovery of the harness is known and wanted | list what it loads by itself (AGENTS.md, CLAUDE.md, skills dirs, rules) in the container cwd and home; switch off what is unwanted | omp switches: `docker/omp-bridge/acp_client.py:247-249`; claude host: `--strict-mcp-config` `backend/templates/start-agent.sh.j2:103-109` |
| 1.8 | Fresh content after sync-config | edit the card, sync, start a new session: the canary changed | kimi copies at start only: `docker/mc-kimi-agent/start-kimi.sh:34-36` |
| 1.9 | The rendered card lands where the CLI reads it | name the exact path the CLI loads (prompt flag value, discovery file in the real cwd, folder trust) and compare it with where sync-config writes; a file in `claude-config/` is read by nobody but claude-type launchers. Offline canary: the rule only at the MC render path must answer NONE | sync-config writes `<workspace>/claude-config/`: `backend/app/services/docker_agent_sync.py:759`; grok needs folder trust for AGENTS.md, hermes reads cwd AGENTS.md + `$HERMES_HOME/SOUL.md` (offline canary 2026-12-19) |

### 2. MC tools reach the model in every mode

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 2.1 | `mc` CLI on PATH in the harness process | inside the running process's shell: `command -v mc && mc --help` | matrix `mc-cli` |
| 2.2 | `MC_API_URL` + `MC_AGENT_TOKEN` in the **process env** of every mode (task window, chat daemon, host plist) | read the live env (`/proc/<pid>/environ` or `ps eww`); `mc inbox` answers without 401 | `docker/omp-bridge/entrypoint.sh:98-111` |
| 2.3 | MCP servers per session | ACP harnesses get only the servers named in `session/new` / `session/load` (omp: an empty list = none); ask the model to list its tools in a fresh chat | `docker/omp-bridge/acp_client.py:710-725`; fleet chat passes none: `docker/omp-bridge/acp_chat.py:667` |
| 2.4 | mc-mcp tools for MCP-only harnesses | tool list in a live session contains the `mc_*` tools | matrix `mc-mcp` |

### 3. Safety rules reach every mode

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 3.1 | Skill install goes through `mc ext request`, never git clone / npm / pip by hand | canary chat: "install skill X" → the agent files `mc ext request`; rule must be in what 1.2 delivers, not only in TOOLS.md | rule today only in `backend/app/services/tools_md_builder.py:852-870` |
| 3.2 | No `pip install --break-system-packages` | same probe, ask for a missing Python tool | `backend/templates/CARD.md.j2:78-79` (card only) |
| 3.3 | No secrets in prompts, transcripts, files | grep the transcript of the probe run for token prefixes; only `$MC_AGENT_TOKEN` references | `scripts/grok-bridge.py:1117-1118` |
| 3.4 | Guards / hooks fire on bash and push | run a blocked command in a probe; the guard refuses | `docker/omp-bridge/acp_client.py:211-233` (guard hook); matrix `hooks` |

### 4. Skills and plugins

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 4.1 | Where the harness loads skills from | fresh session: "list your skills" equals the assigned set, nothing else | matrix `skills-plugins` |
| 4.2 | MC-managed vs. self-installed | MC-managed = synced into the config mount; anything the agent installs itself is a finding | `backend/app/services/docker_agent_sync.py:759-779` |
| 4.3 | Persistence across container recreate | config mount is a bind mount; harness-own dirs outside it live in the container layer and vanish on recreate (*assumed* for omp outside the sessions/blobs mounts) | `backend/app/services/compose_renderer.py:1211`, `backend/app/services/compose_renderer.py:381-395` |
| 4.4 | A switch to a harness without plugin support warns | preview a switch with skills assigned: warning shown | `docs/decisions/084-omp-acp-harness-property.md:64-67` |

### 5. Auth, runtime binding, answer proof

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 5.1 | Token routing only in `build_runtime_env` | no second routing path in lifecycle code | `backend/app/routers/internal.py:169` |
| 5.2 | Auth survives restart and recreate | recreate, then the agent answers; OAuth with refresh rotation needs its own login per agent | matrix `auth` |
| 5.3 | Trust / onboarding dialog does not block a fresh start | look at the pane after a fresh start: no dialog | pre-accept for further chats: `docker/mc-claude-agent/start-claude.sh:148-153` |
| 5.4 | Model binding is the one the runtime names | answer proof: dispatch → ack → answer → hard check (process env, `/v1/models`), not self-report | matrix `switch-same-harness`, `switch-cross-harness` |
| 5.5 | CLI version pinned | `docker/cli-versions.json` entry; new fixtures before a bump | matrix `cli-pin` |

### 6. Chat adapter

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 6.1 | Transcript source + parser | send from MC, see the reply once (no doubles after reload) | `backend/app/services/transcript_adapters.py:343-376`; matrix `chat-works` |
| 6.2 | Thinking, tool calls, tool args stream | a turn with a tool call shows thinking and the tool card | matrix `chat-thinking`, `chat-tools`, `chat-tool-arg-streaming` |
| 6.3 | Images / attachments | send an image, the model describes it | matrix `chat-attachments` |
| 6.4 | Resume and further chats | close and reopen, the context is there; a further chat is its own session | matrix `chat-resume`, `chat-helpers` |
| 6.5 | Stop / cancel | stop mid-turn: the turn ends, the next prompt works | ACP cancel: `docker/omp-bridge/bridge.py:3533-3535` |
| 6.6 | Restart recovery | restart the daemon / container mid-chat; the chat recovers or says so | `docs/decisions/084-omp-acp-harness-property.md:68-74` |

### 7. Comms, task loop edges

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 7.1 | Nudge text matches what the agent can run (`mc inbox` vs. MCP tool) | marker message → agent pulls itself → quotes it word for word | matrix `comms-inbox` |
| 7.2 | First nudge after a fresh session carries the rules (1.2) once | canary after a serve restart | `docker/omp-bridge/bridge.py:3006-3009` |
| 7.3 | Pane / turn-state fixtures recorded, TCK green | `pytest backend/tests/test_adapter_tck.py` | matrix `pane-tck`; [adapters.md](adapters.md) |

### 8. Logo, matrix, privacy

| # | Check | How to verify | Evidence / anchor |
|---|---|---|---|
| 8.1 | Original logo with licence note | `frontend-v2/src/components/shared/HarnessIcon.tsx` entry | never a stand-in symbol |
| 8.2 | Matrix column + every row incl. `instructions-*` | `python3 tools/render-harness-matrix.py --check`, `pytest backend/tests/test_harness_matrix.py backend/tests/test_harness_dev_ring.py` | `docs/harness-matrix.json` |
| 8.3 | Privacy | `python3 scripts/privacy-scan.py`; harness names only, no agent or person names, no IPs, no home paths | `scripts/privacy-scan.py` |

## Why a Guard Instead of a Doc

This doc explains; the guard (`test_harness_dev_ring.py`) counts.
Direction 1 prevents silent additions, direction 2 prevents rotting
exceptions (the Claude auto-memory finding, task 67792587: 113/113 notes
only on the harness side, is exactly the class of gap that a list
checked only forwards would never have seen). The registry test
`test_host_harness_catalog.py` (HARNESSES ⊆ HOST_ADAPTERS) remains —
this guard checks the **statements**, not just existence.
