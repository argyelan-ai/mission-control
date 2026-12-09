# ADR-062 — Jarvis Intelligence: Frontier Delegation, Agent Dispatch, Morning Briefing

**Status:** Accepted
**Date:** 2026-07-10
**Scope:** jarvis_core (frontier/tools/persona/mc_client) · voice_worker · Backend/Services · Backend/Config · Backend/Router (vault) · Infra/Compose · Docs

_Translated from German 2026-12; content unchanged._

## Context

Jarvis (ADR-038/061) is a concierge: take tasks, report status, retrieve
knowledge. So far, however, he cannot (1) answer hard questions (the realtime/
text models are optimized for fast conversation, not for analysis/planning),
(2) let an agent get started directly (only `create_task` as a backlog entry
to Boss), and (3) deliver a proactive morning briefing. Wave C makes Jarvis
intelligent in these three points — without breaking the existing voice/
Telegram experience or the auth boundaries.

## Decision

### C1 — `ask_frontier` tool (frontier delegation)

New module `jarvis_core/frontier.py`: `ask_frontier(question, context_hint)` and
the shared `complete_text(...)` delegate hard questions to a strong OpenAI
text model (a single chat-completions call without tools). Deliberately via
`httpx` directly — exactly like `jarvis_core.brain` (ADR-061), no new SDK.

- **Model choice** via env `JARVIS_FRONTIER_MODEL`, otherwise `DEFAULT_FRONTIER_MODEL`.
  On 2026-07-10, `GET /v1/models` with the operator key returned, among others, `gpt-5.6-luna/
  sol/terra`, `gpt-5.5-pro`, `gpt-5.5`, `gpt-5.4-pro`, `gpt-5-pro`, `gpt-4.1`,
  `gpt-4o`, `o3`, `o1`. Default = **`gpt-5.5`**: the newest clearly named,
  generally available flagship. Deliberately NOT the `-pro` tier (very high
  reasoning latency, blows the 120s concierge budget) and NOT the
  5.6 code names (luna/sol/terra have unclear specializations).
- **Fallback chain:** configured/default model → on call error once
  `gpt-4o` → otherwise an honest error to Jarvis (who narrates it).
- **Timeout** generous (120s), plus a hard 90s overall cap on the
  tool call (including fallback); token-capped (`max_completion_tokens`=800).
  Persona: for complex questions, announce briefly (`„einen Moment, ich denk kurz nach"`; German persona phrase, "one moment, let me think"), <!-- lang-de-ok -->
  repeat the answer condensed in his own words, not read it out like a document.
- **Own feature gate `JARVIS_FRONTIER_ENABLED` (default false)** — every
  ask_frontier call costs money per request, hence opt-in. If it is off, the tool
  is offered in **no** channel schema (voice + Telegram) and the persona passage
  about "delegating hard questions" is not inserted at all (no dead reference).
  Gated in three places: `tools_for`/`openai_tool_schemas` (Telegram schema),
  LiveKit `update_tools` (voice schema) and defensively in `dispatch`. The daily
  briefing job (C3) has its **own** gate `JARVIS_BRIEFING_ENABLED` + a
  max_tokens cap + 1 call/day and is **unaffected** by this gate.
- Available (when the gate is on) on **both** channels (voice + Telegram).

### C2 — `dispatch_to_agent` tool (let an agent start right away)

New tool + `mc_client.dispatch_to_agent(agent_name, instruction, priority)`.
It creates a task and assigns it to the named agent — the **normal
MC dispatch flow** then applies: `POST /api/v1/agent/boards/{board}/tasks` with
`assigned_agent_id != creator` triggers the CLI-bridge dispatch (session start
of the agent) directly in the agent-scoped router (`agent_create_task`). **No new endpoint,
no auth bypass, no direct DB, no writing into sessions.** The `dispatch` field
of the backend response (`{status: dispatched|blocked|not_dispatched|...}`) is
passed through so that Jarvis can honestly say whether the agent really got started.

Distinction from `create_task` (made clear in both tool descriptions):
- `create_task` = **backlog entry**; unknown/missing assignee → fallback
  to Board Lead (Boss) for orchestration.
- `dispatch_to_agent` = **start right away**; `agent_name` is required, fuzzy match
  (reuses `_resolve_agent_id`), but **NO** silent Board Lead fallback
  — unknown name → clear error, so that Jarvis asks back instead of guessing wrong.
- **Minimum quality:** `instruction` < 50 characters is rejected in the tool
  (`instruction_too_thin`) — an agent that starts right away would produce
  faulty work from an instruction that is too thin; Jarvis asks back instead.

### Security — pre-dispatch gating also applies to `dispatch_to_agent`

A `dispatch_to_agent` task is a **parentless root task with explicit
foreign assignment by a non-Board-Lead agent** (Jarvis). The previous
gating condition (`agent_task_status.py`) classified only **sub-tasks** (`parent_task_id
is not None`) as an "executable work item" — parentless tasks bypassed the pre-dispatch gating
(`evaluate_promote_decision`, `HIGH_RISK_TAGS`,
`autonomy_level`) entirely. As a result, Jarvis could have started an agent on a
high-risk task (e.g. `db`/`migration`/`security`) without a risk/autonomy assessment.

**Fix:** The classification is extracted into the pure function
`dispatch_gating.is_executable_work_item(...)` (no fake `parent_task_id`
hack). A task is executable if it is assigned to **another** party AND
(sub-task OR creator is **not** Board Lead). As a result, the
parentless Jarvis dispatch also runs through the full gating; if gating is on, such
a task is conservatively treated as `planning` (auto-promote only on clear
low-risk signals), and Jarvis reports the `dispatch_status` honestly.

Unchanged (secured by regression tests): Board Lead sub-task delegation
stays gated, Board Lead **root** delegation stays ungated (the Board Lead is the
orchestrator), the sub-task path stays gated, self-assigned/unassigned stays
ungated. Gating is switched via `enable_dispatch_gating` (default false) — with
the default configuration nothing changes, the fix closes the bypass for
hardened operation.

### C3 — Daily morning briefing (backend job)

New background loop `app.services.jarvis_briefing.jarvis_briefing_loop`,
started in the FastAPI lifespan following the same pattern as `_vault_lint_loop`/
`_vault_decay_loop` (`create_tracked_task`, cancel on shutdown).

- Daily at the time `JARVIS_BRIEFING_HOUR` (default `06:30` in the usage timezone `USAGE_TIMEZONE`), gated
  on `JARVIS_BRIEFING_ENABLED` (default false) + `OPENAI_API_KEY`.
- Aggregates the `/agent/vault/briefing` data (fresh V1.5 path: age_days,
  staleness, dedup) via the shared `mc_client` (self-call with Jarvis token),
  formats it with `format_briefing_as_context` and has the frontier model
  (C1 code path) write a compact German-language briefing text.
- Writes the result as a **vault note** `Morgenbriefing YYYY-MM-DD` ("morning briefing"; durable)
  and caches it in **Redis** (`mc:jarvis:briefing:{date}`, 36h). The Redis key is
  at the same time the **idempotency guard** (SET NX → max. 1 run/day; on error the
  guard is released so that a later run tries again) and the
  **lag-free read path**.
- The `/agent/vault/briefing` endpoint also returns today's generated briefing as
  `generated_briefing` (+ `generated_briefing_date`). Jarvis' `briefing` tool/
  persona: if a generated briefing from today exists → prefer repeating that;
  otherwise live data + an honest note (`„ein generiertes Morgenbriefing von heute gibt es nicht"`; German runtime phrase, "there is no generated morning briefing from today"). <!-- lang-de-ok -->

## Alternatives

- **`ask_frontier` via the `openai` SDK** → Rejected (new heavyweight
  dependency + lock regeneration), `httpx` is enough — consistent with ADR-061.
- **`dispatch_to_agent` as a new endpoint / direct session write** → Rejected.
  The existing agent-scoped task endpoint already dispatches on assignment; a
  second path would be an auth/lifecycle bypass (cf. `no_second_lifecycle`).
- **Morning briefing as a DB `ScheduledJob`** → Rejected. The feature is env-gated
  (not DB-configured) and needs no job record; the env-gated
  background loop (like vault_lint/decay) is the more fitting, seed-free convention.
- **Reading the briefing note back via vault search** → Rejected in favor of the
  Redis read path (no compaction lag, no snippet truncation, clean
  "today?" check). The vault note remains the durable record.

## Consequences

### Positive
- Jarvis can deliver real analysis/planning (delegated, in his own words),
  start agents immediately and brief proactively — without new auth paths.
- One source of truth: frontier code path shared by tool + briefing; tools
  identical on both channels.
- Default-off (briefing) + fallback chain (frontier) → existing behavior and plain
  GHCR images without config remain unaffected.

### Negative
- The `ask_frontier` tool handler reads `OPENAI_API_KEY`/`JARVIS_FRONTIER_MODEL`
  from the environment (jarvis_core knows no backend settings). In production,
  docker-compose passes both through as real env vars to backend + voice_worker;
  a plain local `.env` without export would silently disable the tool path
  (the briefing job, by contrast, passes `settings.*` explicitly).
- One more env-gated background loop in the backend (low cost, cancel
  on shutdown is handled).

## Non-goals (wave C)

No proactive push message ("Cody is done") — only the synchronous confirmation
at dispatch. No frontier tool use (text delegation only). No UI.
