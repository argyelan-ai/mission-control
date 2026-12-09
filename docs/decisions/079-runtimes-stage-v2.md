# ADR-079 — Runtimes page v2 "The Stage" (Fleet tab behind a switch)

**Status:** Accepted — v2 has been the default since 06.09.2026, v1 (`SlotStage`,
`NEXT_PUBLIC_RUNTIMES_STAGE` switch) was removed in PR 6 "polish". `FleetStage`
is now the only Fleet tab, no rebuild flag needed any more.
**Date:** 2026-09-06
**Scope:** Frontend/State

_Translated from German 2026-12; content unchanged._

## Context

The current Fleet view (`SlotStage.tsx`) shows one tile per **box** (host slot).
If a model runs as a duo across two boxes, the operator sees two almost identical
tiles (the head shows the full model, the worker a stripped-down copy) instead of ONE
coherent picture "one model runs across two boxes". On 06.09.2026 the operator approved the specification
`docs/specs/runtimes-buehne-v2.md` for this (mockup:
`runtimes-a.tpl.html`/`build-a.py`): a running model becomes **one card**
("stage") with the participating boxes as **members**, instead of one tile per box.

The rebuild is large enough (new grouping logic at model level instead of box level, new
flow-light/heat-strip vocabulary, new data source pulse/`GET /hosts/{id}/pulse`) to
build it behind a switch instead of replacing `SlotStage` in place — the operator
needs a click acceptance (desktop + phone) before v2 becomes the default, and three
backend PRs (pulse, stop↔autostart, telemetry history) run in parallel to this
frontend PR.

## Decision

New Fleet view (`frontend-v2/src/app/runtimes/stage/`) behind
`NEXT_PUBLIC_RUNTIMES_STAGE` — `v1` (default, `SlotStage`) or `v2` (`FleetStage`).
`page.tsx`'s Fleet tab branches on the flag; no other tab changes.

- **`FleetStage.tsx`** groups `stageGroups` at model level: `buildStages()`
  (pure function, no hook) takes, per host group, the running runtime chosen by `pickServing()`
  and combines its host plus `member_hosts` into ONE
  stage. Boxes without a running model become `FreeBox`, boxes from
  `sleepingGroups` become `AsleepBox`. If nothing is running and at least one box is
  free (no sleeping one among them), the page shows the empty state.
- **`Stage.tsx`** renders the four zones from the spec (flow light `FlowEdge`,
  sign of life + heat strip `HeatStrip`, instruments `KpiRow`, members
  `MemberRowContainer`, actions `ActionBar`/`PhaseBar` depending on state).
- **Pulse** (`GET /hosts/{id}/pulse`, PR 1, backend in progress in parallel): the
  API client (`api.hosts.pulse`) catches every error (incl. 404, as long as the
  endpoint is not deployed) and returns `available:false` instead of a
  reject — the stage then shows empty cells, never an error banner.
- **Stop↔autostart dispatch gate** (PR 2, backend in progress in parallel): `ActionBar`
  calls `api.runtimes.stop(id, {force})`; a 409 with `{agent, task}` in the body shows
  an inline confirmation row ("Stop anyway") instead of `window.confirm`, a click
  retries with `force:true`. The exact shape of the 409 body is an assumption from
  the spec as long as the backend PR is not merged.
- **HONESTY RULE** (taken over from `SlotStage.tsx`): `Runtime` carries no
  start time — the card therefore shows no invented uptime ("up 2 h 41" remains a
  mockup reference, not a field requirement).
- Existing building blocks remain usable unchanged: `Meter` replacement with
  `transform: scaleX` (new in `MemberRow.tsx`, no layout property
  animated), `HostRecipeSwitcher` (switch-model trigger), `PhaseIndicator`
  (now exported from `SlotStage.tsx`, reused by `PhaseBar.tsx`),
  `DeviceModeStrip` (compact mode quad, reused unchanged),
  `grouping.ts` (`pickServing`/`pickSlot`, unchanged).

### Cockpit (PR 5, `stage/cockpit/`)

Since PR 5, the gear icon on `ActionBar`/`FreeBox`/`AsleepBox` opens `BoxCockpit`
instead of the old `RuntimeDetailPanel` (which remains only for cloud/unassigned
runtimes in `page.tsx`'s Register tab). `FleetStage.tsx` holds the cockpit
state itself (`{members, runtime, activeHostId}`) instead of lifting it to `page.tsx` —
the stage already knows all members of a card, a second lookup there would be duplicated work.

- **Drawer/sheet mechanics**: `SlideOverPanel` got a new `hideHeader`
  switch (backward-compatible, default `false`) — the cockpit needs its
  own header (box name + mono facts + box switcher for duo) instead of the
  generic panel title, but does not want to build backdrop/bottom sheet/Esc/motion
  twice.
- **Five groups** (`TelemetryChart`, `ModeList`, `AutostartGroup`,
  `ConnectionGroup`, `RecipeGroup`) in the anatomy [label 92px | content]
  (`.cockpit-grp`, container query like `.stage-kpi`).
- **`ModeList`** shares `useDeviceModeControl` (now exported from
  `DeviceControl.tsx`) with the quad on the card — one
  mutation path, so card and cockpit can never drift apart.
- **Telemetry history** (`GET /hosts/{id}/metrics/history`, PR 3): the
  backend PR is not yet merged at the time of PR 5.
  `api.hosts.metricsHistory()` catches every error (incl. 404) and returns
  `{points:[]}` — the same honesty fallback as `api.hosts.pulse()`; the
  chart then shows "collecting…" instead of an error.
- **HONESTY gaps, deliberately left open** instead of invented fields:
  Autostart does not show the latest start **events** as a timeline
  (`ActivityEvent` carries no `host_id` — no correlation possible without
  guessing), but falls back to `HostAutostartStatus.last_attempt_at`/
  `last_result` (one line). The log path from the mockup is dropped
  entirely (no backend field carries it). The fan percentage in mode/telemetry
  is likewise dropped (`DeviceState` carries none).

## Alternatives

- **Rebuild `SlotStage.tsx` in place:** rejected — no way back without a redeploy,
  and three backend contracts (pulse/stop gate/telemetry history) are not yet merged
  at the time of this PR. A switch allows delivering the frontend
  before the backend PRs and only switching over after the operator's click acceptance.
- **Keep grouping at box level, only change the look:** rejected — the
  spec explicitly demands "one model = one card"; that is a
  data/grouping change, not a pure CSS change.

## Consequences

### Positive
- A duo model is readable as ONE coherent picture instead of two tiles.
- The way back is a flag flip (rebuild), not a rollback of data-model changes —
  `FleetStage`/`Stage`/… touch nothing that `SlotStage` reads or writes.
- The absence of the pulse endpoint (backend PR 1 not yet deployed) does not break the page
  — verified via `api.hosts.pulse`'s own catch-all.

### Negative
- Two parallel Fleet implementations (`SlotStage` + `stage/`) until wave 6
  (polish) removes `SlotStage` — double maintenance for the transition period.
- The stop dispatch gate 409 contract is an assumption; if the merged
  backend PR changes the shape (e.g. `detail` as a string instead of an `{agent,task}` object),
  `ActionBar.tsx`'s `parseStopConflict()` must be updated.
- "Speed solo" (zone 2) has no data source yet (catalog/bench field is missing in the
  frontend contract) — the card shows "–" until that follows.

## References

- Spec: `docs/specs/runtimes-buehne-v2.md` (worktree `buehne-spec`)
- Affected files: `frontend-v2/src/app/runtimes/stage/*`,
  `frontend-v2/src/app/runtimes/page.tsx` (switch + Fleet tab branch),
  `frontend-v2/src/app/runtimes/SlotStage.tsx` (only `PhaseIndicator` exported),
  `frontend-v2/src/lib/api.ts` (`hosts.pulse`, `runtimes.stop({force})`),
  `frontend-v2/src/lib/types.ts` (`HostPulse`, `RuntimeStopConflict`,
  `RuntimeActionResult.autostart_disabled`)
- Related ADRs: ADR-076 (round-shape language), ADR-078 (slot runtime/box URL)
