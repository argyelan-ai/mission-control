# PR3 Task 10 Report — ADR + Documentation

**Date:** 2026-07-11  
**Branch:** feat/bench-studio  
**Commit:** 1ae41f71

## Status: COMPLETE

## What was done

### 1. ADR number verified

According to progress.md and the actual state of `docs/decisions/`:
- ADR-066: taken (grok harness)
- ADR-067: free, but noted in progress.md as "skipped"
- ADR-068: taken (grok bridge v2)
- ADR-069: next free number → used

### 2. Created `docs/decisions/069-benchmark-studio.md`

Complete ADR in German, in the style of ADR-065. Covered:

- **Context:** the operator's goal (visual LLM demos as video on X), 3 architectural tensions
- **Decision:** 5 building blocks across 3 PRs with all implementation details
  - Building block 1: `post_media()` (core)
  - Building block 2: mc-playwright `/record`+`/compose` (core)
  - Building block 3: `prompt_templates` (core, PR 2)
  - Building block 4: `bench_studio` vertical (orchestrator, drafts, routers, DB, frontend)
  - Building block 5: inbox preview
  - Hook registry `x_post_resolved_hooks`
  - `task_done_hooks` ungated
  - Draft idempotency 409 guard + pipeline reuse
  - Edited text wins
- **Alternatives:** 5 rejected options with reasons
- **Consequences:** positive (4) + negative/known weaknesses (5):
  - Crash recovery gap (rendering/composing stay stuck after a backend crash)
  - Theoretical race window in the 409 guard (no DB unique constraint)
  - Expired-pending blocks re-draft
  - X video limit constants not stored (follow-up)
  - sharedSubpath duplication
- **References:** all relevant code files + ADR-033/044/065

### 3. Updated `docs/decisions/README.md`

New table row inserted after the ADR-068 entry. Compact one-line summary
of the whole decision including all 5 building blocks and weaknesses.

### 4. Updated `docs/ARCHITECTURE.md`

- **Last update** header: 2026-05-17 → 2026-07-11
- **New section `### 7. Vertical modules + content building blocks`** between §6 (LLM
  Runtime Registry) and "Core flows":
  - Table of active verticals (news_studio, bench_studio)
  - Table of hook registries (task_done_hooks, tools_md_sections, x_post_resolved_hooks)
  - Table of core publishing building blocks (text-post, media-post, draft-api, hook)
  - mc-playwright record+compose (volume change ro→rw mentioned)
  - bench_studio vertical (backend, DB tables, frontend, prompt library)
- **Change history entry** at the top (2026-07-11): full summary
  of the 3-PR series (like the existing 2026-07-10 entries)

### 5. Ran `python3 tools/generate-code-map.py`

Code map regenerated (2550 lines, 109641 characters) — no change vs. HEAD
(already current after task 9).

## Commit

```
1ae41f71  docs(adr): add ADR-069 — Benchmark Studio vertical + core building blocks
```

All 3 files in one commit:
- `docs/decisions/069-benchmark-studio.md` (new, 128 lines)
- `docs/decisions/README.md` (+1 index entry line)
- `docs/ARCHITECTURE.md` (+79 lines section 7 + changelog entry)

## Concerns / notes

- **ADR-067 is a gap** — progress.md says "ADR 067 free but skipped".
  The gap is therefore deliberate and documented in the numbering note of ADR-069.
- **code-map.md had no changes** — the tool ran through cleanly, but the
  generated file is bit-identical to HEAD (code changes from tasks 1-9 had
  already kept the map current).
- **Numbering at merge:** if another PR claims 067 between now and the merge,
  this ADR must be renumbered to 070 (the numbering note in the ADR
  itself documents the process).

---

## Fix-Append: Rerender Gate + ADR-069 Corrections

**Date:** 2026-07-11  
**Commit:** 722d42ab

### Fix 1 — Rerender gate widened (TDD)

- **Test written first** (`test_rerender_allowed_from_composing`): challenge with
  `status="composing"` → POST rerender → expected 200. Test red (409) before the fix.
- **Fix applied** in `backend/app/verticals/bench_studio/routers.py` line 206:
  gate widened from `("review", "drafted", "failed")` to
  `("review", "drafted", "failed", "rendering", "composing")`.
- **Test green** after the fix. All 13 tests in `test_bench_router.py` passed.

### Fix 2 — ADR-069 corrections (4 sub-fixes)

- **2a (Expired-pending):** Paragraph corrected — `x_post` is not renewable;
  the approval watchdog (`health_checks.py::_check_expired_approvals`) automatically sets expired
  `x_post` approvals to `status="expired"` on the next sweep,
  which resolves the 409 guard. Block window = TTL until the next sweep.
- **2b (Crash recovery gap):** Text updated — the gate now explicitly allows
  `rendering`/`composing`, so an operator reset via rerender is possible even in the stuck state.
- **2c (Endpoint list):** `(create, list, get, start, rerender)` → `(create, list, get,
  draft, rerender, retry)` — there is no "start" endpoint; draft + retry is correct instead.
- **2d (sharedSubpath):** Direction reversed — the vertical defines its own
  narrow helper instead of using the core helper `mediaPathToFilesLocation`.

### Fix 3 — `__init__.py` docstring

`ADR-044, ADR-066` → `ADR-044, ADR-069` in
`backend/app/verticals/bench_studio/__init__.py`.

### Test summary

13 passed, 0 failed (`tests/test_bench_router.py`, 2.09s).
