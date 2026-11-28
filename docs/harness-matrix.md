<!-- GENERATED FILE — DO NOT EDIT BY HAND. -->
<!-- Source: docs/harness-matrix.json · regenerate: python3 tools/render-harness-matrix.py -->
<!-- Guard: backend/tests/test_harness_matrix.py fails when this file and the source drift. -->

# Harness matrix

What every harness can do in Mission Control, and how mature it is — one place, so nobody has to dig the facts together again.

- **Source:** [`docs/harness-matrix.json`](harness-matrix.json) — the per-harness matrix below **and** the dev-ring declarations of [harness-dev-ring.md](harness-dev-ring.md) (24 task capabilities per harness × place).
- **Guard:** `backend/tests/test_harness_matrix.py` turns red when a harness known in code has no column, when this file drifts from the source, or when cited evidence no longer exists. `backend/tests/test_harness_dev_ring.py` guards the ring section.
- Columns are the harnesses MC knows in code (`harness_compat`, `host_harness_adapter`, `compose_renderer`) plus the terminal session of ADR-100 stage 2c.

**Status words**

- `yes` — works today; the cell cites code (`path:line`) or a dated live measurement
- `partial` — works with a named limit (one place only, behind a switch, …); evidence cited
- `no` — absent today — by design, not applicable, or a known gap; carries `since` (decided or first recorded) + `recheck` (how we would notice it changed)
- `open` — unproven — a counted gap, never a guess

Places: `C` = container (cli-bridge image), `H` = host (launchd adapter). Numbers in brackets point to the evidence list at the end.

## Columns

| Capability | Claude Code | OpenClaude | omp | Kimi Code | Hermes | Grok Build | Voice (realtime) | Terminal session (guest card) |
|---|---|---|---|---|---|---|---|---|
| Code name | `claude` | `openclaude` | `omp` | `kimi` | `hermes` | `grok` | `jarvis` | `guest-session` |
| Kind | harness | harness | harness | harness | harness | harness | harness | session |
| Places | container, host | container, host | container, host | container, host | host | host | host | — |
| **Maturity** | **stable** — the lead agent runs on it (host) and heads are offered; dev ring complete except ssh-push | **experimental** — no live agent; head run unproven; host binary far behind the pinned version | **stable** — the local-model agent (container, ACP chat with thinking, tools, resume); pinned 18.14.2 | **frozen** — task loop wired, but no live agent, no MC chat, cloud only, not offered as head (needs --yolo) | **frozen** — agent paused since quiet mode (ADR-085); MC chat kept until its own app is stable (ADR-100 §5) | **frozen** — agent paused since quiet mode (ADR-085); xAI cloud only; no MC chat; not offered as head | **frozen** — voice concierge, no task loop; to be replaced by the lead agent's voice (ROADMAP Stop 3) | **beta** — ADR-100 stage 2c, shipped 2026-11-01 (#1014, #1015); Claude Code hook only, not yet measured in daily use |
| Last verified | 2026-11-02 | 2026-11-02 | 2026-11-28 | 2026-11-02 | 2026-11-02 | 2026-11-02 | 2026-11-02 | 2026-11-02 |
| Dev-ring score | C: 23 yes / 1 no / 0 open; H: 23 yes / 1 no / 0 open | C: 20 yes / 1 no / 3 open; H: 21 yes / 1 no / 2 open | C: 23 yes / 1 no / 0 open; H: 21 yes / 1 no / 2 open | C: 22 yes / 1 no / 1 open; H: 22 yes / 1 no / 1 open | H: 14 yes / 1 no / 9 open | H: 22 yes / 1 no / 1 open | not in the ring | not in the ring |
| Open cells (this table) | 3 | 10 | 2 | 4 | 10 | 10 | 4 | 4 |

## Runtime and model

| Capability | Claude Code | OpenClaude | omp | Kimi Code | Hermes | Grok Build | Voice (realtime) | Terminal session (guest card) |
|---|---|---|---|---|---|---|---|---|
| Wire protocol | **yes** `anthropic` [1] | **yes** `openai` [2] | **yes** `openai` [3] | **yes** `kimi` — Moonshot managed endpoint, own OAuth files [4][5] | **yes** `openai` [6] | **yes** `grok` — xAI cloud over its own OAuth [7][8] | **yes** `voice` — realtime speech socket [9][10] | **no** — a terminal session is not an MC agent — it binds no MC runtime; its own CLI decides the model (since 2026-11-01) [11] |
| Runtimes it can bind to | **yes** — runtimes of type `anthropic*` / slug `anthropic-claude-*` [12] | **yes** — every OpenAI-compatible type (vllm_docker, llamacpp_docker, ssh_process, lmstudio, openai_compatible, unsloth, cloud) [13][14] | **yes** — every OpenAI-compatible type; must keep a binding or the container will not boot [13][14][15] | **partial** — only the `kimi-cloud` seed runtime; the binding is a display anchor [4][16] | **yes** — every OpenAI-compatible type (host only) [13][14] | **partial** — only the `grok-cloud` seed runtime; the binding is a display anchor [7][17] | **yes** — `voice_openai` or `voice_xai` [9][18] | **no** — a terminal session is not an MC agent — no runtime binding (since 2026-11-01) [11] |
| Local (self-hosted) models | **partial** — fleet matrix says no (anthropic protocol only); heads can run it on a local engine via `ANTHROPIC_BASE_URL` — experimental v1 [1][19] | **yes** — any OpenAI-compatible local engine [13][14] | **yes** — the default local harness; local runtimes get longer turn and task deadlines [13][14][20] | **no** — cloud only; a custom provider in config.toml is not wired (since 2026-07-24) [4] | **yes** — any OpenAI-compatible local engine [13][14] | **no** — xAI cloud only (since 2026-09-16) [7] | **no** — cloud voice providers only (since 2026-09-16) [21] | **no** — a terminal session is not an MC agent — its own CLI setup decides (since 2026-11-01) [11] |
| Runtime switch in MC (same harness) | **yes** — C: any cli-bridge agent; H: in place through the host adapter [22][23] | **yes** — C and H, same mechanism [22][23] | **yes** — C and H, same mechanism [22][23] | **no** — one runtime type only (`kimi-cloud`) — nothing to switch to (since 2026-07-24) [5] | **yes** — in place through the host adapter (single host session) [23][24] | **no** — one runtime only (`grok-cloud`) — nothing to switch to (since 2026-09-16) [8] | **yes** — provider switch (OpenAI ↔ xAI) in place; takes effect on the next call [25][22] | **no** — a terminal session is not an MC agent — no runtime binding (since 2026-11-01) [11] |
| Harness change in a switch (cross-image, ADR-086) | **partial** — C: yes (image change → container recreate); H: the in-place path keeps the old harness's adapter — unproven [26][27][24] | **partial** — C: yes (image change → container recreate); H: the in-place path keeps the old harness's adapter — unproven [26][27][24] | **partial** — C: yes (image change → container recreate); H: the in-place path keeps the old harness's adapter — unproven [26][27][24] | **partial** — C: yes (image change → container recreate); H: the in-place path keeps the old harness's adapter — unproven [26][27][24] | **no** — host-only singleton bridge; no image to change to (since 2026-09-16) [28] | **no** — host-only singleton bridge; no image to change to (since 2026-09-16) [28] | **no** — a voice runtime is refused for every other harness and vice versa (since 2026-09-16) [29] | **no** — a terminal session is not an MC agent — no runtime binding (since 2026-11-01) [11] |

## Task loop

| Capability | Claude Code | OpenClaude | omp | Kimi Code | Hermes | Grok Build | Voice (realtime) | Terminal session (guest card) |
|---|---|---|---|---|---|---|---|---|
| Task prompt reaches the turn boundary (dev ring `dispatch-prompt`) | **yes** — C: yes · H: yes [30][31][32] | **open** — C: open · H: yes [33][34] | **yes** — C: yes · H: yes [35][36][33][37] | **yes** — C: yes · H: yes [38][31][39] | **yes** — H: yes [40][41] | **yes** — H: yes [42] | **no** — voice worker, no task loop — not in the dev ring (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — it takes no tasks (since 2026-11-01) [11] |
| Ack: backend sees in_progress (dev ring `ack-transition`) | **yes** — C: yes · H: yes [43] | **yes** — C: yes · H: yes [43] | **yes** — C: yes · H: yes [43] | **yes** — C: yes · H: yes [43] | **yes** — H: yes [43] | **yes** — H: yes [43] | **no** — voice worker, no task loop — not in the dev ring (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — it takes no tasks (since 2026-11-01) [11] |
| Heartbeat carries context % (dev ring `heartbeat-context`) | **yes** — C: yes · H: yes [44][32] | **open** — C: open · H: open | **open** — C: yes · H: open [45] | **open** — C: open · H: open | **open** — H: open | **open** — H: open | **no** — voice worker, no task loop — not in the dev ring (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — it takes no tasks (since 2026-11-01) [11] |
| `mc` CLI in reach (which image bakes it) | **yes** — C: mc-claude-agent; H: installer symlinks `~/.local/bin/mc` [46][47] | **partial** — C: mc-agent-base; H: relies on the shared host symlink — unproven for an openclaude host agent [48] | **partial** — C: mc-omp-agent (live in the container); H: relies on the shared host symlink — unproven [49][50] | **partial** — C: mc-kimi-agent; H: relies on the shared host symlink — unproven [51] | **no** — no `mc` CLI on its PATH — hermes reaches MC only through the mc-mcp tools (since 2026-07-23) [52] | **open** — the bridge says the agent drives a 'copied mc CLI', but no installer for the grok host was found [53] | **no** — uses its own MC client package, not the CLI (since 2026-09-16) [54] | **partial** — the operator puts `scripts/mc-cli/mc` on PATH by hand (setup step 3) [55] |
| Finish with reflection (dev ring `cli-finish`) | **yes** — C: yes · H: yes [46][47] | **yes** — C: yes · H: yes [48][47] | **yes** — C: yes · H: yes [49][50][47] | **yes** — C: yes · H: yes [51][47] | **yes** — H: yes [52][56] | **yes** — H: yes [53][47] | **no** — voice worker, no task loop — not in the dev ring (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — it takes no tasks (since 2026-11-01) [11] |
| MC tools over MCP (mc-mcp) | **no** — no mc-mcp entry is rendered for claude agents (MCP servers come from the per-agent registry) (since 2026-11-02) [57] | **no** — same as claude — no mc-mcp entry rendered (since 2026-11-02) [57] | **partial** — MC renders no mc-mcp entry for its omp agents (they use the `mc` CLI and the bridge); an omp process registered by hand works cards through the worker flow (ADR-101) — needs tool discovery off, see docs/setup/mcp-worker.md [58][59] | **open** — no kimi MCP config for mc-mcp found | **yes** — the config patcher registers `mcp_servers.mc` in agent mode [60][61] | **open** — no mc-mcp reference in the grok bridge | **no** — not a tool-using CLI (since 2026-09-16) [25] | **partial** — mc-mcp switches to agent mode on the session file; the operator registers it by hand [62] |
| Offered as a head (one job, own worktree) | **yes** [63] | **partial** — offered, but a head run is unproven [63][64] | **yes** — the default head harness [63] | **no** — unattended only with `--yolo` (a permission bypass, forbidden) (since 2026-09-24) [63] | **no** — singleton host bridge, not a one-shot process (since 2026-09-24) [63] | **no** — xAI cloud only, `-p` banned (since 2026-09-24) [63] | **no** — voice worker, no task loop — not a coding harness (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — it is the operator's own session (since 2026-11-01) [11] |

## MC chat (ADR-090 remote control)

| Capability | Claude Code | OpenClaude | omp | Kimi Code | Hermes | Grok Build | Voice (realtime) | Terminal session (guest card) |
|---|---|---|---|---|---|---|---|---|
| Chat works (send from MC, see the reply) | **partial** — C: tmux input into any cli-bridge agent; H: only the lead agent's session (slug list, not harness). Further chats (#1044/#1046/#1053): with `chat_record_enabled` (default off) each further chat of a Claude container agent has its own claude process in its own window and `send_text` routes the message to it; not measured live here [65][66][67][68][69] | **partial** — C only (claude parser with the openclaude process); H: no input channel [70][71] | **partial** — C: headless ACP chat; H: no input channel (ACP needs cli-bridge) [72][73] | **no** — input reaches the container TUI, but there is no transcript adapter — the chat shows nothing (since 2026-11-02) [74] | **partial** — only with `HERMES_DRIVER=acp` (hermes-bridge holds the ACP daemon) [75][76] | **no** — no transcript adapter and no chat input channel (since 2026-11-02) [65][71] | **no** — not in the sessions chat; voice has its own channel (ADR-091) (since 2026-09-16) [71] | **no** — MC chat features for coding-CLI sessions are parked; the vendor's remote control covers the phone (since 2026-11-01) [11] |
| Helpers (subagents) shown with their state | **yes** — launch state from toolUseResult, end from the task notification; one helpers line per stretch [77][78] | **open** — same parser as claude; never measured for openclaude | **yes** — task tool: helpers from arguments/progress; the end from async-result or the job tool (poll/await); the async-result text with the helpers' output stays visible [79][80][81] | **no** — no transcript adapter — the chat shows nothing (since 2026-11-18) [74] | **open** — shares the omp parser; not measured on a hermes transcript | **no** — no transcript adapter (since 2026-11-18) [65] | **no** — voice worker, no task loop — no subagents (since 2026-11-18) [25] | **no** — MC chat features for coding-CLI sessions are parked (since 2026-11-18) [11] |
| Thinking shown | **no** — Claude Code writes thinking encrypted (empty text) — the parser skips it (since 2026-09-01) [82] | **open** — same parser as claude; never measured for openclaude | **yes** — live 'Thinking' preview plus a capped thought in the transcript [83][84] | **no** — input reaches the container TUI, but there is no transcript adapter — the chat shows nothing (since 2026-11-02) [74] | **open** — shares the omp parser; not measured on a hermes transcript [76] | **no** — no transcript adapter and no chat input channel (since 2026-11-02) [65][71] | **no** — not in the sessions chat; voice has its own channel (ADR-091) (since 2026-09-16) [71] | **no** — MC chat features for coding-CLI sessions are parked; the vendor's remote control covers the phone (since 2026-11-01) [11] |
| Tool calls shown | **yes** — tool events with edit stats [85][86] | **open** — same parser as claude; never measured for openclaude | **yes** — live tool output, per-edit diffs, file chips (P1) [87][88] | **no** — input reaches the container TUI, but there is no transcript adapter — the chat shows nothing (since 2026-11-02) [74] | **open** — shares the omp parser; not measured on a hermes transcript | **no** — no transcript adapter and no chat input channel (since 2026-11-02) [65][71] | **no** — not in the sessions chat; voice has its own channel (ADR-091) (since 2026-09-16) [71] | **no** — MC chat features for coding-CLI sessions are parked; the vendor's remote control covers the phone (since 2026-11-01) [11] |
| Tool arguments stream while generated | **open** — the tail reads finished transcript lines; no streaming path found | **open** — same as claude | **no** — arguments are taken once, when the tool call starts (since 2026-11-02) [88] | **no** — input reaches the container TUI, but there is no transcript adapter — the chat shows nothing (since 2026-11-02) [74] | **open** — shares the omp mapper; not measured | **no** — no transcript adapter and no chat input channel (since 2026-11-02) [65][71] | **no** — not in the sessions chat; voice has its own channel (ADR-091) (since 2026-09-16) [71] | **no** — MC chat features for coding-CLI sessions are parked; the vendor's remote control covers the phone (since 2026-11-01) [11] |
| Images / attachments into the chat | **open** — attachments arrive as a `[Anhang: <path>]` text line; whether the model sees the image is unmeasured | **open** — same as claude | **open** — same text line; ADR-090 lists 'send an image' (P5) as a package, not found built [89] | **no** — input reaches the container TUI, but there is no transcript adapter — the chat shows nothing (since 2026-11-02) [74] | **open** — same as omp | **no** — no transcript adapter and no chat input channel (since 2026-11-02) [65][71] | **no** — not in the sessions chat; voice has its own channel (ADR-091) (since 2026-09-16) [71] | **no** — MC chat features for coding-CLI sessions are parked; the vendor's remote control covers the phone (since 2026-11-01) [11] |
| Session resume after restart | **partial** — the agent's own chat: no resume-id logic found for the tmux path. Further chats (with `chat_record_enabled`, default off): each has a pinned session id, first start `--session-id`, later opens `--resume <id>`; not measured live here [90] | **open** — same as claude | **yes** — `session/load` of the stored id; on failure a new session and a reset card. With the chat record on, each further chat of the agent resumes its own pinned session (chats slice S2) [91][92][93] | **no** — input reaches the container TUI, but there is no transcript adapter — the chat shows nothing (since 2026-11-02) [74] | **open** — the spec names one contract for omp and hermes; hermes resume not read [73] | **no** — no transcript adapter and no chat input channel (since 2026-11-02) [65][71] | **no** — not in the sessions chat; voice has its own channel (ADR-091) (since 2026-09-16) [71] | **no** — MC chat features for coding-CLI sessions are parked; the vendor's remote control covers the phone (since 2026-11-01) [11] |
| Switch a chat's pair with a handoff (ADR-105, record flag) | **partial** — the model of the agent's own chat (`/model`); a further chat's restart has no registered driver yet and ends `failed` / `no_chat_runner` [94] | **no** — cannot hold chats in the record (since 2026-11-19) [95][96] | **partial** — further chats (S3 item C): model change in the chat's own session, stop for switch with the queue held in the daemon until the switch, a refused `done` report rolls back, a model not applied fails the switch, package sent to the shim over stdin, `session/load` first, else a new session with the package as the first prompt's context (cap 160 000, M2 unmeasured), switch back; only on the agent's own runtime (`other_runtime`), not from a chat whose agent has no omp daemon [97][98][99] | **no** — cannot hold chats in the record (since 2026-11-19) [95][96] | **no** — cannot hold chats in the record (host chat bridge has no switch op) (since 2026-11-19) [95][96] | **no** — cannot hold chats in the record (since 2026-11-19) [95][96] | **no** — cannot hold chats in the record (since 2026-11-19) [95][96] | **no** — cannot hold chats in the record (since 2026-11-19) [95][96] |
| Own phone app / remote control outside MC | **yes** — the vendor ships a remote control from the phone [100] | **open** — no mention in the repo | **no** — no app of its own — the MC chat is its remote control (since 2026-11-01) [100][11] | **open** — no mention in the repo | **partial** — beta app; MC chat stays until it is stable [11][101] | **open** — no mention in the repo | **no** — the voice concierge is reached through MC (since 2026-09-16) [25] | **yes** — a Claude Code terminal session: the vendor's remote control [100] |

## Cross-harness comms (ADR-100)

| Capability | Claude Code | OpenClaude | omp | Kimi Code | Hermes | Grok Build | Voice (realtime) | Terminal session (guest card) |
|---|---|---|---|---|---|---|---|---|
| `comms:talk` usable | **yes** — explicit per-agent grant, harness-agnostic (an empty scope list does not grant it) [102][103] | **yes** — explicit per-agent grant, harness-agnostic (an empty scope list does not grant it) [102][103] | **yes** — explicit per-agent grant, harness-agnostic (an empty scope list does not grant it) [102][103] | **yes** — explicit per-agent grant, harness-agnostic (an empty scope list does not grant it) [102][103] | **yes** — explicit per-agent grant, harness-agnostic (an empty scope list does not grant it) [102][103] | **yes** — explicit per-agent grant, harness-agnostic (an empty scope list does not grant it) [102][103] | **open** — the grant is per agent and would work in principle; never exercised for the voice agent [102] | **yes** — the session token carries only `comms:talk` [104] |
| `mc who` / `mc send` in the docs it reads | **no** — CARD.md does not list who/send (CARD_VERBS); only `mc docs tasks` / `mc help` show them (since 2026-11-02) [105] | **no** — CARD.md does not list who/send (CARD_VERBS); only `mc docs tasks` / `mc help` show them (since 2026-11-02) [105] | **no** — CARD.md does not list who/send (CARD_VERBS); only `mc docs tasks` / `mc help` show them (since 2026-11-02) [105] | **no** — CARD.md does not list who/send (CARD_VERBS); only `mc docs tasks` / `mc help` show them (since 2026-11-02) [105] | **yes** — the `mc_who` / `mc_send` MCP tools carry their own docstrings [106][107] | **no** — CARD.md does not list who/send (CARD_VERBS); only `mc docs tasks` / `mc help` show them (since 2026-11-02) [105] | **no** — voice worker, no task loop — not wired (since 2026-09-16) [25] | **yes** — setup and verbs in the hook README [108] |
| Inbox delivery (nudge + pull) | **yes** — poll.sh pastes one wake-up line; the agent pulls with `mc inbox` [109] | **yes** — shared poll.sh [109] | **yes** — bridge nudge + pull (ADR-071 port) [110] | **yes** — shared poll.sh, nudge mode [109][39] | **yes** — bridge nudge pointing at the `mc_inbox` MCP tool [111] | **yes** — grok-bridge nudge + pull [112] | **open** — no inbox path for the voice agent found | **partial** — a one-line notice only; reading is opt-in (`MC_COMMS_AUTO_READ=1`) [113] |
| Listed in `mc who` | **yes** — from its agent row once `comms:talk` is granted [102][114] | **yes** — from its agent row once `comms:talk` is granted [102][114] | **yes** — from its agent row once `comms:talk` is granted [102][114] | **yes** — from its agent row once `comms:talk` is granted [102][114] | **yes** — from its agent row once `comms:talk` is granted [102][114] | **yes** — from its agent row once `comms:talk` is granted [102][114] | **open** — would follow from a grant; never exercised | **yes** — enrolled by `mc hello` from the session-start hook [115] |
| Auto-enrol hook | **no** — agents need no hook: the agent row is the directory entry (since 2026-11-01) [102] | **no** — agents need no hook: the agent row is the directory entry (since 2026-11-01) [102] | **no** — agents need no hook: the agent row is the directory entry (since 2026-11-01) [102] | **no** — agents need no hook: the agent row is the directory entry (since 2026-11-01) [102] | **no** — agents need no hook: the agent row is the directory entry (since 2026-11-01) [102] | **no** — agents need no hook: the agent row is the directory entry (since 2026-11-01) [102] | **no** — voice worker, no task loop — no directory hook (since 2026-09-16) [25] | **yes** — SessionStart / UserPromptSubmit / Stop / SessionEnd hooks [116] |
| Busy / idle presence | **yes** — derived from agent liveness and run state — one presence source [114] | **yes** — derived from agent liveness and run state — one presence source [114] | **yes** — derived from agent liveness and run state — one presence source [114] | **yes** — derived from agent liveness and run state — one presence source [114] | **yes** — derived from agent liveness and run state — one presence source [114] | **yes** — derived from agent liveness and run state — one presence source [114] | **open** — would follow from agent liveness; not exercised | **yes** — the hook reports busy on prompt and idle on stop [117][118] |
| Box status (`mc box status`) | **yes** — `mc box` verb (scope tasks:read) [119] | **yes** — `mc box` verb in the image [119][48] | **yes** — `mc box` verb, live in the container [119][50] | **yes** — `mc box` verb in the image [119][51] | **yes** — `mc_box_status` MCP tool [120] | **open** — depends on the `mc` CLI on the grok host, which is unproven | **no** — voice worker, no task loop — not wired (since 2026-09-16) [25] | **open** — box status needs tasks:read; a session token carries only comms:talk — not measured |
| Web search (`mc search` / MCP `web_search`) | **partial** — `mc search` verb -> GET /api/v1/search (SearXNG via SEARCH_URL); needs a rebuilt agent image and a running engine — not yet run live [121][122][46] | **partial** — `mc search` verb in the image after a rebuild — not yet run live [121][48] | **partial** — `mc search` verb (omp agents use the `mc` CLI) — not yet run live [121][122] | **partial** — `mc search` verb in the image after a rebuild — not yet run live [121][51] | **partial** — MCP tool `web_search` (agent mode, own token) — not yet run live [123] | **open** — depends on the `mc` CLI on the grok host, which is unproven | **no** — voice worker, no task loop — not wired (since 2026-11-28) | **no** — the proxy takes a user or agent token; a session token (comms:talk only) is refused and mc-mcp does not offer `web_search` to a session (since 2026-11-28) [123] |

## Extensions

| Capability | Claude Code | OpenClaude | omp | Kimi Code | Hermes | Grok Build | Voice (realtime) | Terminal session (guest card) |
|---|---|---|---|---|---|---|---|---|
| Claude-Code skills / plugins managed by MC | **yes** — C: claude-config/skills + settings.json plugins; H: skills only — the host config writer mirrors the assigned skills into claude-config/.claude/skills and the launcher loads them with --add-dir (plugins/MCP: not written for host agents); host end to end not yet measured — needs deploy, sync-config and a restart of the host agent [124][125][126][127][128] | **yes** [129] | **partial** — skills yes: omp reads the synced ~/.claude/skills folder (container); Claude-Code plugins no (own config surface) [130][131] | **no** — own config surfaces (since 2026-09-16) [132] | **no** — host-only, all capabilities off (since 2026-09-16) [133] | **no** — host-only, all capabilities off (since 2026-09-16) [133] | **no** — not in HARNESS_CAPABILITIES; falls to the all-off row (since 2026-09-16) [134] | **no** — a terminal session is not an MC agent — the operator's own CLI setup (since 2026-11-01) [11] |
| Ask the operator for a skill (`mc ext` / MCP `ext_request`) | **yes** — `mc ext search\|request\|status` (require_agent; request waits for the operator, plain-text skills only); the installed skill takes effect from the next chat start [135][46] | **yes** — `mc ext` verb in the image [135][48] | **yes** — `mc ext` verb in the image; the installed skill lands in the synced skills folder and takes effect from the next chat start (see skills-plugins) [135][49] | **partial** — `mc ext` verb in the image; MC skill files are not applied to kimi (see skills-plugins) [135][51] | **partial** — MCP tools `ext_request` / `ext_status`; MC skill files are not applied to hermes (see skills-plugins) [136] | **open** — depends on the `mc` CLI on the grok host, which is unproven | **no** — voice worker, no tool loop (since 2026-11-28) [25] | **open** — the install-request routes take an agent token; whether a guest session token passes require_agent is not measured |
| Subagents on the agent's own model | **open** — native in the CLI; MC neither configures nor measures them | **open** — native in the CLI; not measured | **yes** — the config renderer pins subagent roles (task, scout, reviewer) to the bound model [137] | **open** — not measured | **open** — not measured | **open** — not measured | **no** — voice worker, no task loop — no subagents (since 2026-09-16) [25] | **open** — the operator's own CLI; not MC's concern |
| Turn hooks wired by MC | **yes** — UserPromptSubmit / Stop turn-signal hooks + statusLine in settings.json [138] | **partial** — only when the bound runtime speaks the anthropic protocol [139] | **yes** — guard hook (bash lesson guards) and turn-end hook [140][141] | **yes** — `[[hooks]]` UserPromptSubmit / Stop in config.toml [142] | **open** — none found | **open** — none found | **no** — voice worker, no task loop — no hooks (since 2026-09-16) [25] | **yes** — the comms hook in the operator's own settings [116] |

## Operations

| Capability | Claude Code | OpenClaude | omp | Kimi Code | Hermes | Grok Build | Voice (realtime) | Terminal session (guest card) |
|---|---|---|---|---|---|---|---|---|
| Provisioning path | **yes** — C: cli-bridge provision; H: generic staged host path (plist + run.sh + agent.env + poll.sh) [143][144] | **yes** — same as claude [143][144] | **yes** — same as claude; host omp also gets its own models.yml profile [144][145] | **yes** — C: cli-bridge provision; H: adapter bootstrap [146][147] | **yes** — adapter bootstrap (singleton) [148][149] | **yes** — adapter bootstrap (singleton) [150][151] | **no** — owned by the voice-worker compose service; bootstrap refuses (since 2026-09-16) [25] | **yes** — an admin issues a guest card; the hook enrols the session [152] |
| Config sync (`sync-config`) | **yes** — C: files + optional container restart; H: files only, no restart [153] | **yes** — C: files + optional container restart; H: files only, no restart [153] | **yes** — C: files + optional container restart; H: files only, no restart [153] | **yes** — C: files + optional container restart; H: files only, no restart [153] | **yes** — host files only, no restart [153] | **yes** — host files only, no restart [153] | **no** — nothing to sync; the binding is read per call (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — nothing to sync (since 2026-11-01) [11] |
| Token / auth model | **yes** — Claude account OAuth token from the vault (`CLAUDE_CODE_OAUTH_TOKEN`) [154] | **yes** — `OPENAI_API_KEY`: agent secret first, then runtime secret; keyless local runtimes get none [155] | **yes** — same as openclaude [155] | **yes** — own OAuth credential files in the per-agent config mount; no env token [156] | **yes** — same as openclaude [155] | **yes** — its own OAuth session; MC renders only control-plane vars [7] | **yes** — voice-worker env, or the vault via `/agent/voice/credentials` [157] | **yes** — guest card (≤ 7 days, mode 0600) → per-session token [158] |
| Pinned CLI version | **yes** 2.1.308 [159] | **yes** 0.30.0 [160] | **yes** 18.10.1 — with sha256 [161] | **yes** 0.29.1 — with sha256 [162] | **no** — not in cli-versions.json (since 2026-11-02) [163] | **yes** 0.2.93 [164] | **no** — voice worker, no task loop — no CLI (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — the operator's own CLI (since 2026-11-01) [11] |
| Binary on the host PATH (live) | **yes** 2.1.316 [165] | **partial** 0.1.8 — far behind the pin (0.30.0) [166] | **partial** 16.2.13 — host binary behind the pin; the container runs 18.10.1 [167] | **partial** 0.27.0 — behind the pin (0.29.1) [168] | **yes** v0.18.0 [169] | **yes** 0.2.93 — matches the pin [170] | **no** — voice worker, no task loop — no CLI (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — the operator's own CLI (since 2026-11-01) [11] |
| Pane fixtures in the adapter TCK | **yes** [171] | **yes** [172] | **no** — container omp runs headless over ACP — no pane to scrape (since 2026-11-02) [173] | **yes** [174] | **open** — no fixtures; the hermes TUI path greps its own paste | **open** — no fixtures; the grok bridge scrapes its pane without a TCK | **no** — voice worker, no task loop — no pane (since 2026-09-16) [25] | **no** — a terminal session is not an MC agent — not MC-driven (since 2026-11-01) [11] |
| Known limits | **partial** — fleet matrix refuses local runtimes (heads only, experimental); host chat bound to the lead agent's slug [175][71] | **partial** — turn-signal hooks and statusLine only on anthropic-protocol runtimes [139] | **partial** — stream idle timeout raised to 1 h (engines that hold tool arguments send nothing for minutes); cannot boot without a runtime binding [176][15] | **partial** — OAuth refresh rotation kills copied credential files; unattended only with `--yolo` [4][177] | **partial** — the only harness reading the thinking switch; ACP chat only behind `HERMES_DRIVER=acp` [178][179] | **partial** — `-p` banned fleet-wide; one persistent TUI per host [53] | **partial** — realtime voice only; one provider per call [21] | **partial** — one card enrols at most 5 live sessions sharing one rate limit; a second terminal in the same folder stays out [180][181] |
| Live agents on this harness | **yes** — 1 active host agent (the lead) [182] | **no** — no agent (since 2026-11-02) [182] | **yes** — 1 active container agent [182] | **no** — no agent (since 2026-11-02) [182] | **no** — 1 agent, paused (since 2026-09-22) [182] | **no** — 1 agent, paused (since 2026-09-22) [182] | **yes** — 1 active voice agent [182] | **open** — guest sessions are not agent rows; not counted |

## Maturity levels

- `stable` — in daily use and covered by tests; changes need the normal gates
- `beta` — shipped and working, not yet proven in daily use
- `experimental` — wired in code, never proven end to end
- `frozen` — kept and guarded, no new features (quiet mode, ADR-085) — or on its way out

## How to change this

1. Edit `docs/harness-matrix.json` (a new harness: add a column, a cell in every row, and — for an agent harness — its dev-ring rows).
2. Every `yes` / `partial` cell cites `path:line` or `live:YYYY-MM-DD <what was measured>`; every `no` carries `since` + `recheck`; unknown is `open`, never a guess.
3. Run `python3 tools/render-harness-matrix.py` and commit both files. `backend/tests/test_harness_matrix.py` fails until you do.

## Evidence

1. [`backend/app/services/harness_compat.py:75`](../backend/app/services/harness_compat.py#L75)
2. [`backend/app/services/harness_compat.py:76`](../backend/app/services/harness_compat.py#L76)
3. [`backend/app/services/harness_compat.py:77`](../backend/app/services/harness_compat.py#L77)
4. [`backend/app/services/harness_compat.py:65-73`](../backend/app/services/harness_compat.py#L65-L73)
5. [`backend/app/services/harness_compat.py:80`](../backend/app/services/harness_compat.py#L80)
6. [`backend/app/services/harness_compat.py:78`](../backend/app/services/harness_compat.py#L78)
7. [`backend/app/services/harness_compat.py:59-64`](../backend/app/services/harness_compat.py#L59-L64)
8. [`backend/app/services/harness_compat.py:79`](../backend/app/services/harness_compat.py#L79)
9. [`backend/app/services/harness_compat.py:47-50`](../backend/app/services/harness_compat.py#L47-L50)
10. [`backend/app/services/harness_compat.py:87`](../backend/app/services/harness_compat.py#L87)
11. [`docs/decisions/100-foundation-and-cross-harness-comms.md:97-104`](../docs/decisions/100-foundation-and-cross-harness-comms.md#L97-L104)
12. [`backend/app/services/harness_compat.py:113-116`](../backend/app/services/harness_compat.py#L113-L116)
13. [`backend/app/services/harness_compat.py:36-41`](../backend/app/services/harness_compat.py#L36-L41)
14. [`backend/app/services/harness_compat.py:132-133`](../backend/app/services/harness_compat.py#L132-L133)
15. [`backend/app/services/harness_compat.py:247-258`](../backend/app/services/harness_compat.py#L247-L258)
16. [`backend/app/services/harness_compat.py:122-125`](../backend/app/services/harness_compat.py#L122-L125)
17. [`backend/app/services/harness_compat.py:117-121`](../backend/app/services/harness_compat.py#L117-L121)
18. [`backend/app/services/harness_compat.py:126-131`](../backend/app/services/harness_compat.py#L126-L131)
19. [`docs/specs/head-launcher.md:124`](../docs/specs/head-launcher.md#L124)
20. [`docs/specs/head-launcher.md:122`](../docs/specs/head-launcher.md#L122)
21. [`backend/app/services/harness_compat.py:43-50`](../backend/app/services/harness_compat.py#L43-L50)
22. [`backend/app/services/host_harness_adapter.py:497-511`](../backend/app/services/host_harness_adapter.py#L497-L511)
23. [`backend/app/services/host_harness_adapter.py:484-494`](../backend/app/services/host_harness_adapter.py#L484-L494)
24. [`backend/app/services/agent_runtime_switch.py:884-898`](../backend/app/services/agent_runtime_switch.py#L884-L898)
25. [`backend/app/services/host_harness_adapter.py:363-375`](../backend/app/services/host_harness_adapter.py#L363-L375)
26. [`backend/app/services/agent_runtime_switch.py:793`](../backend/app/services/agent_runtime_switch.py#L793)
27. [`backend/app/services/agent_runtime_switch.py:849-854`](../backend/app/services/agent_runtime_switch.py#L849-L854)
28. [`backend/app/services/harness_compat.py:52-57`](../backend/app/services/harness_compat.py#L52-L57)
29. [`backend/app/services/agent_runtime_switch.py:802-808`](../backend/app/services/agent_runtime_switch.py#L802-L808)
30. [`docker/mc-claude-agent/entrypoint.sh:253-255`](../docker/mc-claude-agent/entrypoint.sh#L253-L255)
31. [`docker/shared/poll.sh:254-256`](../docker/shared/poll.sh#L254-L256)
32. [`docker/boss-host/entrypoint.sh:6`](../docker/boss-host/entrypoint.sh#L6)
33. [`backend/app/services/host_harness_adapter.py:263-270`](../backend/app/services/host_harness_adapter.py#L263-L270)
34. [`backend/app/services/host_harness_adapter.py:326-338`](../backend/app/services/host_harness_adapter.py#L326-L338)
35. [`docker/omp-bridge/bridge.py:1204`](../docker/omp-bridge/bridge.py#L1204)
36. [`docker/omp-bridge/bridge.py:3488`](../docker/omp-bridge/bridge.py#L3488)
37. [`backend/app/services/host_harness_adapter.py:340-362`](../backend/app/services/host_harness_adapter.py#L340-L362)
38. [`docker/mc-kimi-agent/entrypoint.sh:188`](../docker/mc-kimi-agent/entrypoint.sh#L188)
39. [`docker/kimi-host/entrypoint.sh:113-115`](../docker/kimi-host/entrypoint.sh#L113-L115)
40. [`scripts/hermes-bridge.py:444`](../scripts/hermes-bridge.py#L444)
41. [`scripts/hermes-bridge.py:509`](../scripts/hermes-bridge.py#L509)
42. [`scripts/grok-bridge.py:405`](../scripts/grok-bridge.py#L405)
43. [`backend/app/routers/agent_scoped.py:333-337`](../backend/app/routers/agent_scoped.py#L333-L337)
44. [`docker/shared/poll.sh:733-744`](../docker/shared/poll.sh#L733-L744)
45. [`docker/omp-bridge/bridge.py:2161-2196`](../docker/omp-bridge/bridge.py#L2161-L2196)
46. [`docker/mc-claude-agent/Dockerfile:164-167`](../docker/mc-claude-agent/Dockerfile#L164-L167)
47. [`scripts/install-boss-host.sh:127-141`](../scripts/install-boss-host.sh#L127-L141)
48. [`docker/mc-agent-base/Dockerfile:128-131`](../docker/mc-agent-base/Dockerfile#L128-L131)
49. [`docker/omp-bridge/Dockerfile:150-152`](../docker/omp-bridge/Dockerfile#L150-L152)
50. live measurement — 2026-11-02 omp container: `mc` on PATH, verbs include finish/hello/who/send/box
51. [`docker/mc-kimi-agent/Dockerfile:123-126`](../docker/mc-kimi-agent/Dockerfile#L123-L126)
52. [`scripts/hermes-bridge.py:958-963`](../scripts/hermes-bridge.py#L958-L963)
53. [`scripts/grok-bridge.py:5-14`](../scripts/grok-bridge.py#L5-L14)
54. [`voice_worker/Dockerfile:46-49`](../voice_worker/Dockerfile#L46-L49)
55. [`scripts/comms/claude-code/README.md:14-15`](../scripts/comms/claude-code/README.md#L14-L15)
56. [`scripts/mc-mcp.py:460-476`](../scripts/mc-mcp.py#L460-L476)
57. [`backend/app/services/mcp_sync.py:39-66`](../backend/app/services/mcp_sync.py#L39-L66)
58. [`docs/specs/chat-over-acp.md:604`](../docs/specs/chat-over-acp.md#L604)
59. live measurement — 2026-11-13 omp 16.2.13 (print mode, local model, only the mc server): handbook, next task, checklist, progress, vault write, finish refused on an open checklist item, then card done in 69 s
60. [`scripts/hermes-config-patch.py:76-84`](../scripts/hermes-config-patch.py#L76-L84)
61. [`scripts/mc-mcp.py:1-16`](../scripts/mc-mcp.py#L1-L16)
62. [`scripts/mc-mcp.py:52-64`](../scripts/mc-mcp.py#L52-L64)
63. [`backend/app/services/heads/pairs.py:27-29`](../backend/app/services/heads/pairs.py#L27-L29)
64. [`docs/specs/head-launcher.md:123`](../docs/specs/head-launcher.md#L123)
65. [`backend/app/services/transcript_adapters.py:343-353`](../backend/app/services/transcript_adapters.py#L343-L353)
66. [`backend/app/services/agent_chat_input.py:635-656`](../backend/app/services/agent_chat_input.py#L635-L656)
67. [`backend/app/services/agent_chat_input.py:962-985`](../backend/app/services/agent_chat_input.py#L962-L985)
68. [`backend/app/services/acp_chat_chats.py:82-95`](../backend/app/services/acp_chat_chats.py#L82-L95)
69. [`backend/app/config.py:447`](../backend/app/config.py#L447)
70. [`backend/app/services/transcript_adapters.py:345`](../backend/app/services/transcript_adapters.py#L345)
71. [`backend/app/services/agent_chat_input.py:651-656`](../backend/app/services/agent_chat_input.py#L651-L656)
72. [`backend/app/services/acp_chat_transport.py:186-195`](../backend/app/services/acp_chat_transport.py#L186-L195)
73. [`docs/specs/chat-over-acp.md:16`](../docs/specs/chat-over-acp.md#L16)
74. [`backend/app/services/transcript_adapters.py:366-376`](../backend/app/services/transcript_adapters.py#L366-L376)
75. [`backend/app/services/acp_chat_transport.py:190-195`](../backend/app/services/acp_chat_transport.py#L190-L195)
76. [`backend/app/services/transcript_adapters.py:346-352`](../backend/app/services/transcript_adapters.py#L346-L352)
77. [`backend/app/services/transcript_chat.py:1189-1212`](../backend/app/services/transcript_chat.py#L1189-L1212)
78. [`frontend-v2/src/components/chat/HelperLine.tsx`](../frontend-v2/src/components/chat/HelperLine.tsx)
79. [`backend/app/services/omp_chat.py:1124-1137`](../backend/app/services/omp_chat.py#L1124-L1137)
80. [`backend/app/services/omp_chat.py:1729-1770`](../backend/app/services/omp_chat.py#L1729-L1770)
81. [`backend/app/services/omp_chat.py:1778-1790`](../backend/app/services/omp_chat.py#L1778-L1790)
82. [`backend/app/services/transcript_chat.py:643-660`](../backend/app/services/transcript_chat.py#L643-L660)
83. [`backend/app/services/transcript_chat.py:1886-1889`](../backend/app/services/transcript_chat.py#L1886-L1889)
84. [`docker/omp-bridge/acp_chat_events.py:176-179`](../docker/omp-bridge/acp_chat_events.py#L176-L179)
85. [`backend/app/services/transcript_chat.py:1702-1703`](../backend/app/services/transcript_chat.py#L1702-L1703)
86. [`backend/app/services/transcript_chat.py:1829`](../backend/app/services/transcript_chat.py#L1829)
87. [`docs/decisions/090-chat-as-remote-control.md:64-68`](../docs/decisions/090-chat-as-remote-control.md#L64-L68)
88. [`docker/omp-bridge/acp_chat_events.py:1457-1470`](../docker/omp-bridge/acp_chat_events.py#L1457-L1470)
89. [`docs/decisions/090-chat-as-remote-control.md:88`](../docs/decisions/090-chat-as-remote-control.md#L88)
90. [`backend/app/services/claude_chat_runner.py:219-241`](../backend/app/services/claude_chat_runner.py#L219-L241)
91. [`docs/specs/chat-over-acp.md:228-231`](../docs/specs/chat-over-acp.md#L228-L231)
92. [`docker/omp-bridge/acp_chat.py:538`](../docker/omp-bridge/acp_chat.py#L538)
93. [`docker/omp-bridge/acp_chat_pool.py:186`](../docker/omp-bridge/acp_chat_pool.py#L186)
94. [`backend/app/services/chat_switch.py:142-154`](../backend/app/services/chat_switch.py#L142-L154)
95. [`backend/app/services/chat_record.py:640`](../backend/app/services/chat_record.py#L640)
96. [`backend/app/services/chat_switch.py:476-477`](../backend/app/services/chat_switch.py#L476-L477)
97. [`backend/app/services/acp_chat_chats.py:164-339`](../backend/app/services/acp_chat_chats.py#L164-L339)
98. [`docker/omp-bridge/acp_chat_pool.py:398-737`](../docker/omp-bridge/acp_chat_pool.py#L398-L737)
99. [`docs/specs/chat-over-acp.md:684-746`](../docs/specs/chat-over-acp.md#L684-L746)
100. [`docs/decisions/100-foundation-and-cross-harness-comms.md:44-48`](../docs/decisions/100-foundation-and-cross-harness-comms.md#L44-L48)
101. [`docs/decisions/100-foundation-and-cross-harness-comms.md:164`](../docs/decisions/100-foundation-and-cross-harness-comms.md#L164)
102. [`backend/app/services/comms_directory.py:79-84`](../backend/app/services/comms_directory.py#L79-L84)
103. [`backend/app/comms_auth.py:54-60`](../backend/app/comms_auth.py#L54-L60)
104. [`backend/app/routers/agent_comms.py:97-111`](../backend/app/routers/agent_comms.py#L97-L111)
105. [`backend/app/agent_doc_constants.py:214-218`](../backend/app/agent_doc_constants.py#L214-L218)
106. [`scripts/mc-mcp.py:1054-1055`](../scripts/mc-mcp.py#L1054-L1055)
107. [`scripts/mc-mcp.py:1080-1081`](../scripts/mc-mcp.py#L1080-L1081)
108. [`scripts/comms/claude-code/README.md:1-30`](../scripts/comms/claude-code/README.md#L1-L30)
109. [`docker/shared/poll.sh:146-148`](../docker/shared/poll.sh#L146-L148)
110. [`docker/omp-bridge/bridge.py:2344-2353`](../docker/omp-bridge/bridge.py#L2344-L2353)
111. [`scripts/hermes-bridge.py:958-967`](../scripts/hermes-bridge.py#L958-L967)
112. [`scripts/grok-bridge.py:141`](../scripts/grok-bridge.py#L141)
113. [`scripts/comms/claude-code/README.md:24-25`](../scripts/comms/claude-code/README.md#L24-L25)
114. [`backend/app/services/comms_directory.py:194-235`](../backend/app/services/comms_directory.py#L194-L235)
115. [`scripts/comms/claude-code/mc-comms-hook.py:122`](../scripts/comms/claude-code/mc-comms-hook.py#L122)
116. [`scripts/comms/claude-code/hooks.example.json:1-8`](../scripts/comms/claude-code/hooks.example.json#L1-L8)
117. [`scripts/comms/claude-code/mc-comms-hook.py:138`](../scripts/comms/claude-code/mc-comms-hook.py#L138)
118. [`scripts/comms/claude-code/mc-comms-hook.py:152`](../scripts/comms/claude-code/mc-comms-hook.py#L152)
119. [`scripts/mc-cli/mc_cli/commands.py:4268-4269`](../scripts/mc-cli/mc_cli/commands.py#L4268-L4269)
120. [`scripts/mc-mcp.py:991-992`](../scripts/mc-mcp.py#L991-L992)
121. [`scripts/mc-cli/mc_cli/commands.py:4327-4328`](../scripts/mc-cli/mc_cli/commands.py#L4327-L4328)
122. [`backend/app/routers/search.py:92-93`](../backend/app/routers/search.py#L92-L93)
123. [`scripts/mc-mcp.py:2103-2104`](../scripts/mc-mcp.py#L2103-L2104)
124. [`backend/app/services/harness_compat.py:343-349`](../backend/app/services/harness_compat.py#L343-L349)
125. [`backend/app/services/docker_agent_sync.py:759-779`](../backend/app/services/docker_agent_sync.py#L759-L779)
126. [`backend/templates/start-agent.sh.j2:108`](../backend/templates/start-agent.sh.j2#L108)
127. [`backend/app/services/install_executor.py:948-987`](../backend/app/services/install_executor.py#L948-L987)
128. live measurement — 2026-11-28 claude -p --add-dir <dir> listed a probe skill from <dir>/.claude/skills; control run without --add-dir did not
129. [`backend/app/services/harness_compat.py:350-356`](../backend/app/services/harness_compat.py#L350-L356)
130. [`backend/app/services/harness_compat.py:357-363`](../backend/app/services/harness_compat.py#L357-L363)
131. live measurement — 2026-11-28 a fresh omp chat in the container named exactly the agent's assigned skills from the synced skills dir, nothing else
132. [`backend/app/services/harness_compat.py:364-370`](../backend/app/services/harness_compat.py#L364-L370)
133. [`backend/app/services/harness_compat.py:373-382`](../backend/app/services/harness_compat.py#L373-L382)
134. [`backend/app/services/harness_compat.py:385-396`](../backend/app/services/harness_compat.py#L385-L396)
135. [`scripts/mc-cli/mc_cli/commands.py:4255-4267`](../scripts/mc-cli/mc_cli/commands.py#L4255-L4267)
136. [`scripts/mc-mcp.py:1130-1131`](../scripts/mc-mcp.py#L1130-L1131)
137. [`docker/omp-bridge/render-omp-config.sh:311-316`](../docker/omp-bridge/render-omp-config.sh#L311-L316)
138. [`backend/templates/cli_agent_settings.json.j2:6-38`](../backend/templates/cli_agent_settings.json.j2#L6-L38)
139. [`backend/app/services/harness_compat.py:399-405`](../backend/app/services/harness_compat.py#L399-L405)
140. [`docker/omp-bridge/guard-hook.mjs:1-20`](../docker/omp-bridge/guard-hook.mjs#L1-L20)
141. [`docker/omp-bridge/turn-end-hook.mjs:1-12`](../docker/omp-bridge/turn-end-hook.mjs#L1-L12)
142. [`docker/mc-kimi-agent/entrypoint.sh:149-162`](../docker/mc-kimi-agent/entrypoint.sh#L149-L162)
143. [`backend/app/routers/agents.py:2000-2015`](../backend/app/routers/agents.py#L2000-L2015)
144. [`backend/app/routers/agents.py:2068-2076`](../backend/app/routers/agents.py#L2068-L2076)
145. [`backend/app/services/host_provisioning.py:87-90`](../backend/app/services/host_provisioning.py#L87-L90)
146. [`backend/app/services/agent_bootstrap.py:489`](../backend/app/services/agent_bootstrap.py#L489)
147. [`backend/app/services/host_harness_adapter.py:164-170`](../backend/app/services/host_harness_adapter.py#L164-L170)
148. [`backend/app/services/agent_bootstrap.py:321`](../backend/app/services/agent_bootstrap.py#L321)
149. [`backend/app/services/host_harness_adapter.py:79-85`](../backend/app/services/host_harness_adapter.py#L79-L85)
150. [`backend/app/services/agent_bootstrap.py:580`](../backend/app/services/agent_bootstrap.py#L580)
151. [`backend/app/services/host_harness_adapter.py:123-129`](../backend/app/services/host_harness_adapter.py#L123-L129)
152. [`scripts/comms/claude-code/README.md:9-17`](../scripts/comms/claude-code/README.md#L9-L17)
153. [`backend/app/routers/agents.py:2165-2176`](../backend/app/routers/agents.py#L2165-L2176)
154. [`backend/app/services/harness_compat.py:195-198`](../backend/app/services/harness_compat.py#L195-L198)
155. [`backend/app/services/harness_compat.py:200-214`](../backend/app/services/harness_compat.py#L200-L214)
156. [`backend/app/routers/internal.py:336-342`](../backend/app/routers/internal.py#L336-L342)
157. [`backend/app/services/harness_compat.py:81-87`](../backend/app/services/harness_compat.py#L81-L87)
158. [`scripts/comms/claude-code/README.md:9-13`](../scripts/comms/claude-code/README.md#L9-L13)
159. [`docker/cli-versions.json:5-7`](../docker/cli-versions.json#L5-L7)
160. [`docker/cli-versions.json:2-4`](../docker/cli-versions.json#L2-L4)
161. [`docker/cli-versions.json:8-11`](../docker/cli-versions.json#L8-L11)
162. [`docker/cli-versions.json:12-15`](../docker/cli-versions.json#L12-L15)
163. [`docker/cli-versions.json:1-19`](../docker/cli-versions.json#L1-L19)
164. [`docker/cli-versions.json:16-18`](../docker/cli-versions.json#L16-L18)
165. live measurement — 2026-11-02 `claude --version` on the host → 2.1.316
166. live measurement — 2026-11-02 `openclaude --version` on the host → 0.1.8
167. live measurement — 2026-11-02 `omp --version` on the host → 16.2.13; in the omp container → 18.10.1
168. live measurement — 2026-11-02 `kimi --version` on the host → 0.27.0
169. live measurement — 2026-11-02 `hermes --version` on the host → v0.18.0
170. live measurement — 2026-11-02 `grok --version` on the host → 0.2.93
171. [`backend/tests/fixtures/panes/claude`](../backend/tests/fixtures/panes/claude)
172. [`backend/tests/fixtures/panes/openclaude`](../backend/tests/fixtures/panes/openclaude)
173. [`backend/app/services/acp_chat_transport.py:186-188`](../backend/app/services/acp_chat_transport.py#L186-L188)
174. [`backend/tests/fixtures/panes/kimi`](../backend/tests/fixtures/panes/kimi)
175. [`backend/app/services/harness_compat.py:144-155`](../backend/app/services/harness_compat.py#L144-L155)
176. [`backend/app/services/harness_compat.py:281-288`](../backend/app/services/harness_compat.py#L281-L288)
177. [`docs/specs/head-launcher.md:125`](../docs/specs/head-launcher.md#L125)
178. [`backend/app/services/harness_compat.py:236-244`](../backend/app/services/harness_compat.py#L236-L244)
179. [`backend/app/services/acp_chat_transport.py:190-191`](../backend/app/services/acp_chat_transport.py#L190-L191)
180. [`scripts/comms/claude-code/README.md:11-13`](../scripts/comms/claude-code/README.md#L11-L13)
181. [`scripts/comms/claude-code/README.md:28-30`](../scripts/comms/claude-code/README.md#L28-L30)
182. live measurement — 2026-11-02 agents table (read-only query): active = 1 claude host agent, 1 omp container agent, 1 jarvis; paused = 1 grok, 1 hermes; no kimi or openclaude agent
