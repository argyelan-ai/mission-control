# ADR-070 — Benchmark Studio as a vertical + core building blocks

**Status:** Accepted
**Date:** 2026-07-11
**Scope:** Backend/Verticals · Backend/DB · Backend/Content · Frontend/Verticals

_Translated from German 2026-12; content unchanged._

> **Note (2026-12-22) — [ADR-117](117-chat-core.md) §14.4.** Operator
> decision: Benchmark Studio is not needed any more. It is retired together
> with the task core in the late retirement stage (list, backup, pause,
> measured non-use, the operator's separate yes, deletion); the old results
> are backed up first. **The prompt library stays** (`prompt_templates` and
> its router); it does not depend on the bench tables. Until that stage the
> code keeps working as built.

**Numbering note:** the highest ADR at branch time was 065. ADR-066 (grok harness) and
ADR-068 (grok bridge v2) were merged to main in the meantime; ADR-067 stayed free
(gap). This decision therefore carries 069 instead of the 066 originally estimated in
the plan. On a merge collision with another parallel branch, renumber
— precedent ADR-064/065.

## Context

The operator wants to post visual one-shot capability demos on X: local Spark models against
frontier models (Claude, Grok), same prompt, video grid. The unique angle:
not a speed benchmark, but aesthetic quality demos — HTML animations, 3D,
mini-games, websites. MC orchestrates the whole chain:

```
Prompt → models generate index.html
       → mc-playwright /record (HTML → video)
       → mc-playwright /compose (N videos → grid with labels)
       → Studio review (operator inspects the grid)
       → Draft → inbox approval (Approval)
       → Post via x_publisher.post_media (X API v2)
```

Design document: `docs/superpowers/specs/2026-07-11-benchmark-studio-design.md`
(approved by the operator, interview 11.07.2026).

Three architectural tensions had to be resolved:

1. **Where does the orchestration belong?** Challenge production is the operator's content business,
   not generic infrastructure. Precedent: the `news_studio` vertical (ADR-044).
2. **How does the vertical learn the outcome of the post?** The publish part deliberately runs via
   Approval + ContentPipeline (ADR-065, "no second lifecycle") — but the core must never import
   a vertical (ADR-044, coupling direction).
3. **Two generation paths (Spark direct vs. fleet dispatch) without introducing a new
   dispatch type.**

## Decision

**5 building blocks across 3 PRs (feat/x-publisher-v2 → feat/prompt-library-inbox →
feat/bench-studio):**

### Building block 1 — Publisher media (core, PR 1)

`services/x_publisher.post_media()` (tweepy media upload, extends `post_text()`) takes
`media_paths: list[str]`; upload via `tweepy.MediaUpload`, `tweet()` with `media_ids`.
Runs through the same approval chain as ADR-065 — the payload grows by `media_paths[]`,
no schema rebuild.

### Building block 2 — Record + compose (core, PR 1, mc-playwright)

Two new endpoints in the `docker/mc-playwright` service:
- `POST /record` — takes a local HTML file or URL, renders it headless,
  records a video (webm); returns `video_path`.
- `POST /compose` — takes N video paths + labels, composes a grid video via ffmpeg.

ffmpeg is installed into the mc-playwright image. The mount `mc_shared_deliverables` was
changed from `ro` to `rw` — the orchestrator writes
`/shared-deliverables/bench-<id>/<label>/index.html`, mc-playwright reads and writes
in the same volume. Precedent: mcp-screenshots mount ro→rw (05.07.).

### Building block 3 — Prompt Library (core, PR 2)

Table `prompt_templates` (migration 0153): `id`/`title`/`body`/`tags`/`created_at`/
`updated_at`. Generic — not tied to challenges. CRUD API under
`/api/v1/prompt-templates` + inbox preview enrichment for `x_post` approvals
(challenge info + media preview).

### Building block 4 — Vertical `bench_studio` (PR 3)

`backend/app/verticals/bench_studio/` + `frontend-v2/src/verticals/bench_studio/` +
flag `benchStudio` in `frontend-v2/src/lib/verticals.ts` (default `true`). Strippable:
delete the directories + flag off = app boots and builds unchanged.

**Tables in the core** (ADR-044 §3): `bench_challenges` + `bench_entries` (migration 0154,
one chain). `bench_entries.task_id` with `ondelete=SET NULL` — bench history survives
task deletion (mc-task-delete-guard). `prompt_text` is a **frozen copy** —
the template stays editable without falsifying history; `prompt_template_id` stays
as provenance (usage history in the studio).

**State machine** (`bench_challenges.status`):
```
generating → rendering → composing → review → drafted → published
                                        ↓         ↓
                                      failed    (re-draft possible)
```
Entry status: `pending → generating → generated → rendered | failed`.

**Orchestrator** (`orchestrator.py`): drives the chain, writes status + error
to the DB at every step. Partial failures do not block: entry `failed` → grid from the
survivors; everything `failed` → challenge `failed`.

**Two generation paths, no new dispatch type:**
- **Spark:** direct call `spark_client` (OpenAI-compatible, `/chat/completions`),
  HTML response to `/shared-deliverables/bench-<id>/<label>/index.html`, usage metrics
  (`duration_ms`, `tokens_in`, `tokens_out`, `tok_per_s`) to `bench_entries.metrics`.
- **Claude/Grok:** normal fleet task via `auto_dispatch_task` with a strict one-shot
  brief ("deliver exactly one `index.html` as the deliverable"), artifact collection via
  the `task_done` hook.

**Router** `/api/v1/bench/*` (operator JWT): six endpoints (create, list, get, draft,
rerender, retry).

**Frontend studio page** `/bench` with two tabs:
- *Challenges* — gallery (status chips, progress polling every 5 s), challenge detail
  (entry videos/screenshots, metrics toggle, draft dialog with character counter).
- *Prompt Library* — search/tags, editor, start-challenge button, usage badge.

### Building block 5 — Inbox preview (core, PR 2 + PR 3)

`ApprovalCard.tsx` recognizes `action_type="x_post"` and shows tweet text, character counter,
playable videos/images — no separate approval UI needed.

### Architecture decision: hook registry instead of core→vertical import

So that the core can flip the challenge status without importing the vertical
(ADR-044 coupling direction), we introduce **`x_post_resolved_hooks`** in
`backend/app/verticals/hooks.py` (core, never stripped). The vertical registers
a callback at app boot; `_handle_x_post_resolution()` in `routers/approvals.py`
calls the registry after every approve/reject and passes `result_dict | None`
through. Before that there were only `task_done_hooks` + `tools_md_sections`.

### Architecture decision: `task_done_hooks` ungated

Both call sites (`routers/tasks.py`, `routers/agent_task_status.py`) only ran if
`task.pipeline_id` was set — bench agent tasks have no pipeline. Gate removed;
hooks self-filter (the registry logs + swallows errors).

### Architecture decision: draft idempotency + pipeline reuse

`POST /bench/{id}/draft` is idempotent: an identical pending draft returns the same
`approval_id` (409 guard). If an expired/rejected approval exists, a
new ContentPipeline is created and referenced; if an active pipeline exists,
it is reused.

### Architecture decision: edited text wins for templates

At draft time: if a `text` parameter is passed, it wins over the
template-generated text (`text` from the template is the default, operator correction
takes precedence). The `prompt_text` in `bench_challenges` always stays the frozen
copy of the generation prompt, never the tweet text.

## Alternatives

- **Bench logic in the core** (like `x_publisher`): rejected — challenge orchestration
  is the operator's content business, not generic infrastructure; ADR-044 exists exactly
  for this. The core should work on every MC installation.
- **Own publish table/status in the vertical** (e.g. a `bench_published` row): rejected
  — violates "no second lifecycle" (ADR-065); Approval + ContentPipeline fully cover
  approval + publish tracking.
- **Core writes challenge status directly** (import of the vertical in `approvals.py`):
  rejected — breaks the ADR-044 coupling direction and every stripped installation.
- **Polling instead of resolved hook** (the vertical checks on GET whether the approval
  is resolved): rejected as the primary mechanism — without an open studio tab `drafted`
  would stay forever; only the failed-task reconcile remains on the GET side as a safety net.
- **SSE stream for challenge progress:** rejected for v1 — there is no
  generic SSE hook in the frontend; 5-s polling is enough for a single-operator
  studio tab (can be retrofitted later without a schema rebuild).
- **Everything in the core** / **everything private without the vertical pattern:** both extremes rejected —
  the former bloats the OSS core, the latter forces a third parallel codebase.

## Consequences

### Positive

- Complete chain (prompt → video grid → X post) in MC, approval as always in the inbox.
  Studio review (operator inspects the grid) and post approval (Approval) are deliberately
  separate gates — a run must never be posted without review.
- Metrics are historized (`bench_entries.metrics` JSON) — speed charts without a schema rebuild
  (spec §8, "we must not paint ourselves into a corner").
- `x_post_resolved_hooks` is generic: the next consumer (e.g. a LinkedIn
  publisher vertical) hooks in identically, without introducing a new hook type.
- `task_done_hooks` ungated → agent tasks without a pipeline can also trigger hooks;
  older hooks (which are only relevant with `pipeline_id`) self-filter.

### Negative (known weaknesses)

- **Crash-recovery gap (design gap, documented):** a backend crash during
  `rendering` or `composing` leaves the challenge stuck in that state — there is
  no automatic re-entry. Operator reset via `POST /bench/{id}/rerender` is possible:
  the gate allows `status in (review, drafted, failed, rendering, composing)`, so
  a manual restart works even in the running/stuck state.
- **Theoretical race window in the 409 guard:** the draft idempotency check does not
  run under a database unique constraint — two simultaneous requests can create two
  approvals within a short time window. Accepted for a single-operator system (frequency
  negligible); solvable with a DB unique constraint in v2.
- **Expired pending approval blocks re-draft:** `x_post` approvals are not
  renewable (only `blocker_decision`/`clarification_question` are renewed —
  `health_checks.py::_check_expired_approvals`). The approval watchdog automatically sets an
  expired, still open `x_post` approval to `status="expired"` on the
  next sweep; this dissolves the 409 guard. Block window = TTL until the
  next watchdog sweep. Declared limitation for v1.
- **X video limit constants not yet defined:** maximum video size/length/
  resolution for the X API are not yet defined as named constants in the code —
  the error on exceeding comes only from the tweepy upload. Follow-up task.
- **`sharedSubpath` duplication:** the vertical defines its own narrow helper
  instead of using the core helper `mediaPathToFilesLocation` — a minor duplication
  that can be addressed in a cleanup PR.
- Stripped installations carry two idle core tables (`bench_challenges`,
  `bench_entries`) — deliberate, ADR-044.
- Hook indirection: debugging requires knowing that `register()` runs at app boot
  and `_handle_x_post_resolution` calls the registry.
- 5-s polling in the studio tab creates baseline load (one operator — accepted).

## Addendum 24.10.2026 — Bench = test engine for B10 ("Test in 2 taps", W1)

**Status:** Accepted (operator decisions D1–D5 of 22.10.2026, all as recommended;
additions 24.10.2026). Concept: `concept 30` rev. 2 (private), contract
`backend/app/verticals/bench_studio/CONTRACT.md`.

**Decision.** The vertical is thawed for wave 0 + wave 1 (D1) and from now on is
the test engine of roadmap B10 ("Equal-quality test … the standard bench
method"). Three classes, never mixed in one table:

- **Class A · Model pure** (now): same prompt (sha), temperature 0.7, direct API
  against **any** OpenAI-compatible runtime (no longer only `settings.spark_llm_url`),
  streaming with `include_usage` → TTFT, decode tok/s (plausibility: ≥ wall-clock average),
  `finish_reason`, reasoning tokens; n = 3, video = run 1 (fixed beforehand, only
  recording). Effort from the probe per (runtime, model, serving_since).
- **Class B · Agent builds** (labelled): existing fleet path (omp, Grok Build),
  one run with a time limit, effort only displayed (D5); always runs **after** class A,
  never simultaneously on the same box.
- **Class C · Speed**: later (W2, `spark-bench-standard`).

**What the vertical does now.** Plan from what MC knows (`GET /bench/plan`: runtime,
served model = name on every artifact, device, recipe, GPU mode, probe levels,
harness from the binding, price type, blockers, time span from history) → one test
per start (`POST /bench/tests`), serial in the vertical's background loop
(`hooks.background_loops`), quiet box (≥ 15 min after serving_since, engine free, no
fleet use in 2 min; "busy" waits max. 10 min, then yellow) → receipt write-once
(`bench_receipts`, new version instead of update) → traffic light (5 red rules R1–R5, rest yellow)
→ X kit (video 16:9 + card 1080×1350 from **one** template, English texts,
footer from `MC_BENCH_FOOTER`) → inbox entry `Approval(action_type="bench_result")`.
Auto-test after a recipe switch (`POST /bench/auto-tests`). Money: local/subscription never with
`$`, real API costs only after confirmation (over $1 twice, D4).

**Replaces (W1 kill list).** The X draft path of this ADR (`drafts.py`, `POST
/challenges/{id}/draft` → `Approval(x_post)` → `x_publisher`, `x_post_resolved_hook`,
`grid-speeds.mp4`) is removed: the operator posts themselves, MC only delivers the kit. Likewise the
old create dialog (`POST /challenges` with 1–6 lines, unlabelled 3–6 grid),
`GET /spark-models` and the Spark-only `/effort-levels`. Existing challenges stay
readable (as protocol v0, unknowns spelled out).

**Unchanged.** Strippable vertical (ADR-044), no task core field (ADR-085 §4: no
`tasks.effort`), one renderer (mc-playwright, new templates + `RENDERER_FEATURES`
`bench_card_v1`, `seeded_random`, `page_check`), no X API.

## References

- `backend/app/models/bench.py` — `BenchChallenge`, `BenchEntry` (SQLModel)
- `backend/alembic/versions/0154_bench_studio_tables.py` — migration
- `backend/app/verticals/hooks.py` — `x_post_resolved_hooks` (new registry)
- `backend/app/verticals/bench_studio/orchestrator.py` — state machine + generation paths
- `backend/app/verticals/bench_studio/w1_*.py` — W1: plan, tests, runner, receipt/traffic light, X kit (addendum 24.10.2026; `drafts.py` removed)
- `backend/app/verticals/bench_studio/routers.py` — `/api/v1/bench/*`
- `frontend-v2/src/verticals/bench_studio/` — BenchStudioPage, ChallengesTab, PromptLibraryTab,
  DraftDialog, NewChallengeDialog, ChallengeDetail, api.ts, types.ts
- `frontend-v2/src/app/bench/page.tsx` — route entry
- `docker/mc-playwright/media.py` — `/record` + `/compose` endpoints
- `docker/mc-playwright/service.py` — ffmpeg call for grid composition
- `backend/app/services/x_publisher.py` — `post_media()` (building block 1, PR 1)
- `backend/alembic/versions/0153_prompt_templates.py` — Prompt Library migration
- Spec: `docs/superpowers/specs/2026-07-11-benchmark-studio-design.md`
- [ADR-044](044-vertical-modules.md) — vertical modules (precedent + coupling direction)
- [ADR-065](065-x-post-publisher.md) — X publisher ("no second lifecycle", approval flow)
- [ADR-033](033-secrets-vs-credentials-boundary.md) — Secrets vs credentials boundary
