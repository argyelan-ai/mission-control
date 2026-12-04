# ADR-073 — Sessions chat view: read-only transcript tailing + tmux input as a second surface

**Status:** Accepted
**Date:** 2026-08-16
**Scope:** Backend/Services · Backend/API · Frontend/Pages · Infra/Runtime

_Translated from German 2026-12; content unchanged._

## Context

The `/sessions` page so far showed exclusively the raw tmux pane (xterm.js over a
PTY WebSocket) as the only way to follow an agent session. That is tiring for a
human to read (terminal scrollback, no markdown, no structured
tool view) — the operator wanted a chat view in the style of Codex/Claude Code web:
full width, collapsible tool rows, approval cards, composer with model/context
display.

The central constraint: **the interactive CLI in tmux must not be touched.**
It is the productive, daily interaction path (operator AND agent type/read there),
hardened live many times (ADR-071 turn signals, recycler, pane UI detection). Any solution
that replaces the TUI or changes its behavior puts the whole fleet at risk.

What does Claude Code (the Docker harness of all 8 worker agents plus Boss) already do that
can be reused? It writes **live, line by line**, a structured
JSONL transcript to `$CLAUDE_CONFIG_DIR/projects/<encoded-cwd>/<sessionId>.jsonl` —
user/assistant messages, `tool_use`/`tool_result` (linked via `toolu_*` IDs),
thinking blocks, subagent sidechains. `services/token_harvester.py` already reads these files
productively for cost attribution and already knows: host path resolution
(`_host_home()`), the Boss privacy heuristic (`_should_attribute_boss_path` — Boss'
`~/.claude` is shared with the operator's private sessions), line-offset resume and the
dedup rule (on the top-level `uuid` field, **never** on `message.id`, which repeats across several
turns). The transcript contains **no** permission prompts,
plan-approval dialogs or menus — those exist only in the pane.

## Decision

**The interactive CLI stays unchanged.** The chat view is a second,
independent read/write surface over the same tmux session:

- **Reading:** a tailer (`services/transcript_chat.py::ChatTailerManager`) polls the
  active session file (1 s interval — macOS bind-mount mtime caching makes
  inotify/watchdog unreliable, polling is the proven pattern from `token_harvester`),
  parses newly appended lines into normalized chat events (`message`/`tool`/
  `thinking`/`command`/`usage`/`state`/`session_changed`) and publishes them to
  `mc:agent:{id}:chat` (Redis pub/sub, `RedisKeys.agent_chat_channel`) → SSE endpoint
  `GET /agents/{id}/chat/stream`. History via `GET /agents/{id}/chat/history`
  (parses the file from the start, paging via `?before=<uuid>`).
- **Writing:** `POST /agents/{id}/chat/input` and `.../chat/keys` deliver text or
  named keys (`Escape`/`Enter`/digits/…) through exactly the channels the
  live terminal page already uses (`services/agent_chat_input.py`, mirrored from
  `cli_terminal.py`): Docker agents via `docker exec … tmux send-keys -t {slug}:0`,
  Boss (host) via a short connection to the host-pty-bridge (`ws://host.docker.internal:7682/`).
  The CLI processes text/slash commands exactly like typed input — MC simulates
  keyboard input, there is no second input path into the CLI.
- **What the transcript does not provide** (permission prompts, menus, ready status) comes
  from a separate **pane-state probe** (`services/pane_state.py`): `tmux
  capture-pane -p` every ~2 s (piggybacked on the tailer tick), heuristic matching against
  known Claude Code prompt shapes (numbered options, question lines, menu footer).
  Deliberately a heuristic classifier, not a parser: no match means `unknown`, never
  a guessed answer — the approval decision stays in the CLI, MC never approves
  automatically.
- **Adapter contract instead of Claude Code special code:** these four building blocks (session
  resolution + parser, tailer, input channel, pane-state probe) are deliberately designed as
  an exchangeable unit per CLI, not as Claude Code logic hard-wired into
  `transcript_chat.py` — the same separation as the
  `HOST_ADAPTERS` contract for host harnesses (ADR-064) and the
  four-function contract for dispatch turn detection (ADR-071). v1 delivers only the
  Claude Code adapter (8 Docker agents + Boss); a second harness (Sparky/openclaude)
  delivers the same four building blocks without touching the SSE core/frontend reducer.
  Reference contract including mandatory discovery checklist:
  `~/.claude/skills/mc-chat-cli-adapter/SKILL.md`.

## Alternatives

- **Agent-SDK-owned sessions** (Claude Agent SDK drives the session instead of the
  interactive TUI): would replace the productive, live-hardened TUI —
  turn signals (ADR-071), recycler behavior, pane UI detection, fixtures hardened for years against real
  CLI versions would all become obsolete. Rejected: blast radius too large
  for a pure display requirement, and the operator keeps typing/reading
  directly in the TUI as usual — a replacement would have created two competing
  truths about the session state.
- **Parse ANSI terminal output** (translate pane bytes/escape sequences into chat
  messages): fragile against any CLI formatting change (box drawing, spinner frames,
  soft wrap), yields no structured tool/thinking/usage data (only text), and
  would have had to be recalibrated for every Claude Code version. Rejected — exactly the
  fallback character that the pane-state probe deliberately takes on only for the narrow subset
  "detect menu/prompt", not for the full chat display.
- **Free, draggable panel system** (Claude Desktop style) for terminal/diff/browser:
  rejected in favor of fixed toggle panels (icon rail) — v1 scope reduction, no
  architectural reason.

## Consequences

### Positive
- **Additive, nearly risk-free:** new route + new endpoints, no existing path
  changed. Rollback = revert the PR, the existing terminal path always stays one
  click away (icon-rail toggle) as fallback/source of truth.
- **Reuse instead of reinvention:** host path resolution, Boss privacy filter and
  the uuid dedup rule come unchanged from `token_harvester` instead of a second,
  potentially diverging implementation.
- **Truthful-status principle:** every displayed state comes from observed data
  (transcript growth, pane probe) — never from an optimistic assumption after
  sending. Prevents the most common error class in Codex-style UIs (a stuck
  "working…", falsely firing approvals).
- **Adapter contract keeps the door open for further harnesses** without the SSE core,
  the Redis channel or the frontend reducer ever needing CLI-specific knowledge.
- **Harness catalog instead of hard-coding is now the pattern, not the exception:**
  after a review complained that the effort-level list AND the model alias map
  were hard-coded Python constants, `services/harness_catalog.py` was built as its own
  module — `/model` picker rows and context window sizes now come from
  real, Redis-cached discovery instead of a list that would have to be updated
  by hand for every new model (see the negative consequence below for the details
  and limits). This is the reference case for every future harness: "what can this
  CLI really do" is observed and cached, never assumed.

### Negative
- **The pane-state probe is structurally a heuristic**, not a parser — a
  Claude Code update that changes menu/prompt layouts can silently break `permission_prompt`
  (ADR-071 has already hit exactly this risk once for the turn-signal scraping layer:
  claude-cli 2.1.x's bare `❯` mid-turn). v1 has no golden-fixture TCK
  like ADR-071 yet — only unit tests against recorded
  pane snapshots. A future CLI version jump needs the same
  fixture catch-up process.
- **Recycler interaction:** the agent recycler kills idle Claude sessions every
  ~5–8 min based on `~/.claude/last-task.marker`. Chat activity was originally
  invisible to it — a running chat conversation with an otherwise idle agent
  was killed mid-conversation (live-gate finding). Fix: `send_text` in
  `agent_chat_input.py` touches the same marker on every input. Any future
  input channel (new harness, new transport) must explicitly account for this coupling,
  otherwise it reproduces the same finding.
- **Fail-closed privacy is a hard correctness requirement, not a nice-to-have:**
  Boss' transcript directory is the operator's personal `~/.claude` — `transcript_allowed()`
  always lets cli-bridge agents through (own, isolated workspace), but gates Boss
  explicitly on `slug in _BOSS_SLUGS` + the `token_harvester` attribution heuristic, and
  every read error (missing/unreadable file) falls to **denied**, never to
  **allowed**. Any future change to Boss' host setup (new checkout path, new
  CWD convention) must be checked against this filter — a silent break would
  pass private sessions through to the chat UI.
- **One additional docker-exec roundtrip every ~2 seconds** (the pane probe) per
  open chat connection — refcounted (`ChatTailerManager.acquire`/`release`) so that N
  browser tabs on the same agent create only one poller, but with many
  simultaneously open chats this is additional Docker load that the pure
  terminal view did not have. The tailer poll itself (1 s), by contrast, is a pure
  local file read, no docker exec.
- **The statusline hook is a fleet-wide single-source-of-truth path (ADR-006):** the
  context-window truth in the composer comes from `docker/shared/statusline-mc.sh`, which
  `plugin_manager.render_agent_settings` rolls out to every claude-harness agent — a
  `settings.json` key (`statusLine`) plus a copy of the script itself
  (`cli_agent_settings.json.j2`), status ledger 7/7 agents. Future changes to the
  script or key must go through this template path, not by hand-editing in the
  container, otherwise the fleet drifts.
- **Effort persistence differs PER LEVEL — the CLI, not we, decides this:**
  `POST /agents/{id}/chat/effort` runs `/effort <level>` in the TUI. Claude Code 2.1.233
  knows six levels, and they split into two classes, empirically verified via
  `settings.json` diffs after each individual level (evidence in
  `.superpowers/sdd/2026-08-13-sessions-chat-view-plan/task-A5-report.md`):
  - **`low` / `medium` / `high` / `xhigh` rewrite the persisted default.** The
    CLI literally confirms "saved as your default for new sessions"; the level applies to
    every fresh session until it is switched again or the next
    `sync-config`/reprovision overwrites it from the template (ADR-006: DB → template
    → file remains the single source of truth — a chat switch is explicitly NOT an
    entry in this chain and can therefore be silently reset).
  - **`max` / `ultracode` apply only to the running session.** The CLI says "this
    session only" and demonstrably leaves `settings.json` untouched. That is CLI design,
    nothing our orchestration builds or could prevent.
  - **`auto` is deliberately NOT in `ALLOWED_EFFORT_LEVELS`:** it is not a seventh level,
    but clears the override. It therefore has no "current value" that a chip could show
    as selected.

  Three consequences that future changes must account for:
  1. **The UI must name the class per level**, not across the board. The effort dropdown in the
     composer writes "becomes default" or "this session only" on each row — a
     single collective line was simply wrong for `max`/`ultracode`.
  2. **Verification must not hang on the status-line badge.** It renders only for the
     four persisting levels; a badge check would have permanently rejected `max`/`ultracode`
     with `effort_switch_failed` — exactly the two levels chosen by someone
     who wants "maximum depth". Therefore the inline confirmation
     (`effort level to <level>`) is checked, which occurs in BOTH wordings.
  3. **The level list does not belong in the frontend.** It comes from
     `GET /chat/history` → `capabilities.effortLevels`, fed from the same
     `ALLOWED_EFFORT_LEVELS` constant against which `set_effort` validates. A new
     CLI version thus changes one line in the backend, not the UI.
- **Harness catalog (models + context windows) — dynamic instead of hard-coded, with
  its own limits (`services/harness_catalog.py`, evidence in the A5 report):**
  - **`/model` picker rows are read from a THROWAWAY tmux window** (never the
    agent's live session — same rule as `set_effort`'s preflight, only here for
    pure discovery, not a switch), cached in Redis under
    `(harness, cli_version)`. A CLI upgrade invalidates the cache automatically via
    the changed version key; `settings.model_aliases` (static map) is now only
    the fallback on a cold cache — no longer the primary source once a catalog
    exists.
  - **Context windows come from a three-stage chain:** current session statusline
    (already existed before, `_stamp_usage_source`) > observed Redis hash
    (`mc:catalog:model-windows`, fed by EVERY fresh statusline read fleet-wide,
    "latest write wins") > static `settings.context_windows` seed > `None`.
    `resolve_context_window()` itself deliberately stays synchronous/Redis-free (takes the
    observed map as a prefetched dict) — otherwise the pure parser core
    would have gained a Redis dependency, and `transcript_chat.py`/`harness_catalog.py`
    would have gotten in each other's way circularly (the tailer, which WRITES observations,
    lives in `transcript_chat.py`).
  - **Discovery never blocks the request path:** a cache miss immediately returns the
    static fallback; the actual throwaway-window discovery runs only
    once per `(harness, cli_version)` (a Redis `SET NX EX` lock prevents parallel
    discovery windows on simultaneous cache misses).
  - **Effort levels deliberately remain the fixed, verified list — no
    auto-reprobe.** A CLI version change is detected (`cli_version` checked against the last
    verified version) and logged once per version (Redis dedup), but NEVER
    triggers an automatic re-discovery: `/effort <level>` writes persistently to
    `settings.json` (see the consequence above), so an unattended reprobe would silently change
    the default of a real agent. A drift warning is a signal for a
    manual phase-0 re-verification, not an auto-fix.
- **v1 scope gap deliberately accepted:** Hermes/Jarvis/Sparky have (as yet) no
  adapter — an honest "no transcript available" state instead of a faked
  chat. Sparky (openclaude dialect) is the most obvious v2 candidate, because
  `token_harvester` already knows part of its transcript dialect.

### Hardening rules that future changes must be checked against (paid for dearly in the
live gate, see `.superpowers/sdd/2026-08-13-sessions-chat-view-plan/progress.md`)
- **The tailer offset is determined/set synchronously in `acquire()` before the task starts**
  (not as the first line of `_run()`), otherwise a first connect would run the entire
  existing transcript through again as "live" events, even though
  `/chat/history` already delivered it.
- **Binary byte reads with explicit offsets** (`_read_new_chunk`), not text mode —
  a multi-byte UTF-8 character split across two polls must be neither
  counted twice nor truncated; decoding happens only after
  line buffering.
- **Dedup on the top-level `uuid`**, both in `read_history` and live in the tailer
  (`_peek_uuid`) — Claude Code can repeat a line identically after a resume.
- **Separate Enter frame per transport, never in the same frame as the text:** the
  Docker path sends text (`tmux send-keys -l --`) and `Enter` as two separate
  `docker exec` calls (a missing second call left messages unsent in
  the input box). The Boss WS path sends text and `\r` as two separate
  WebSocket frames with a 150 ms pause in between — text+Enter in one frame makes the
  Claude TUI paste detection swallow the Enter as part of the pasted text instead of
  submitting it (reproduced live: a message sat unsent for hours).

## References

- Affected files: `backend/app/services/transcript_chat.py`,
  `backend/app/services/pane_state.py`, `backend/app/services/agent_chat_input.py`,
  `backend/app/routers/agent_chat.py`, `backend/app/services/workspace_diff.py`,
  `frontend-v2/src/components/chat/*`, `frontend-v2/src/app/sessions/page.tsx`,
  `frontend-v2/src/lib/chatTypes.ts`, `frontend-v2/src/hooks/useChatStream.ts`
- Design doc: `docs/plans/2026-08-13-sessions-chat-view-design.md` (local, gitignored)
- Implementation ledger: `.superpowers/sdd/2026-08-13-sessions-chat-view-plan/progress.md`
- Adapter onboarding: `~/.claude/skills/mc-chat-cli-adapter/SKILL.md`
- Related ADRs: ADR-071 (adapter contract + golden-fixture TCK — the same
  signal-hierarchy/fixture pattern, here still without a TCK), ADR-064
  (`HOST_ADAPTERS` registry — the same protocol+registry pattern for harness diversity),
  ADR-039 (OpenClaw gateway sunset — the poll-based dispatch path remains completely
  untouched by this second, independent chat surface)
