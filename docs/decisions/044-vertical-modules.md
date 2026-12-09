# ADR-044 — Vertical modules: strippable feature bundles

**Status:** Accepted
**Update 2026-09-29:** The first vertical `news_studio` was discontinued and
removed; migration `0206_drop_news_tables` drops its tables. The reference vertical
is now `bench_studio` (ADR-070). The mechanism itself remains unchanged.
**Date:** 2026-07-02
**Scope:** Backend/Architecture | Frontend/Structure | Release

_Translated from German 2026-12; content unchanged._

## Context

MC contains features that do not belong in the public release (News Studio:
news aggregation, shorts/storyboards, newsletter, content pipeline —
the operator's personal content business, ~16k LOC). In addition, MC should
grow modularly in the long term: being able to enable, strip or
later publish features individually ("stage 2: modular monolith").

## Decision

**Module contract for verticals:**

1. **Backend:** `app/verticals/<name>/` (routers/ + services/) with a
   `register(app)` entrypoint. `app/verticals/__init__.py` does
   pkgutil discovery: existing subpackages are registered, missing ones
   ignored — delete the folder = feature gone, app boots unchanged.
2. **Coupling only via hooks:** `app/verticals/hooks.py` (core, never
   stripped) holds registries (`task_done_hooks`, `tools_md_sections`).
   Core code calls hook lists; verticals fill them in `register()`.
   **Core NEVER imports directly from a vertical package** (tests may
   do so conditionally via try/ImportError).
3. **Models + migrations stay in core.** The schema is identical across both
   variants; stripped installations have idle tables. This keeps the Alembic chain linear and makes upgrades in both
   directions trivial.
4. **Frontend:** `src/verticals/<name>/` (components + vertical-owned
   `types.ts`/`api.ts`). Core navigation gated via flags in
   `src/lib/verticals.ts`. Rule: core imports nothing from
   `src/verticals/` (except the flag-file consumers).
5. **Release:** `release/internal-paths.txt` strips vertical directories;
   `scripts/release-public.sh` flips the frontend flags.

**First vertical:** `news_studio` (7 routers + agent callback + 10 services
backend; news/shorts components + 47 types + 5 API namespaces frontend).

## Alternatives

- **Separate plugin repo per feature (stage 3):** Rejected (for now) —
  separate migration chains, frontend build without dynamic loading,
  versioning matrix; overkill for self-hosted single-operator operation.
- **Release strip only, without a module boundary:** Rejected — without an enforced
  boundary (hooks, import ban) coupling grows back and the strip
  eventually breaks the build.

## Consequences

### Positive
- Public release without News Studio: backend boots (349 instead of 416 OpenAPI
  paths, 0 leftovers), Next production build green, suites green in BOTH
  variants (drift guards conditional).
- Blueprint for all future features: new vertical = folder + register().

### Negative
- Idle tables in stripped installations (deliberate, see above).
- The hook registry is an indirect code path — debugging requires knowing
  that `register()` runs during app setup.

## Verification (2026-07-02)
Boot diff with/without the package, export boot, Next build of the export, backend
2518 green, frontend 93 green, tsc stress test without vertical directories.
