# ADR-078 — Slot runtime: agents attach to the box URL, not to the recipe

**Status:** Accepted
**Date:** 2026-09-05
**Scope:** Backend/Runtime · Backend/DB · Backend/API · Backend/Dispatch · Docker/Agent-Images · Frontend/Runtimes
**Builds on:** ADR-054 (runtime watcher, "engine leads, MC follows"), ADR-077 (one recipe model), ADR-048 (host registry), ADR-049 (omp bridge)

_Translated from German 2026-12; content unchanged._

## Context

On a GPU box exactly ONE large model runs at any time, and all recipes of that
box listen on the **same URL** (convention: port 8000). The recipe switcher
(ADR-077) thus swaps the model behind an unchanged address.

An agent currently hangs on exactly ONE runtime row (`agents.runtime_id`). The
bootstrap renders `OPENAI_BASE_URL` and `OPENAI_MODEL` from it
(`routers/internal.py`). But every recipe start creates its OWN runtime row
(`recipe_switcher.build_runtime_from_recipe`). This results in the bug:

> After a recipe change the agent keeps requesting the model name of the OLD
> recipe. The engine no longer knows it and answers 404.

Proven live on 2026-09-05: ten runtime rows pointed to the same box URL, only
two of them were switched on — and several agents hung on retired rows. The
only way out so far was an agent runtime switch (`agent_runtime_switch`), i.e. a
container restart with health deadline, rollback path and trust dialog —
expensive and fragile, and actually built for something else (deliberately
moving an agent to a DIFFERENT box or to the cloud).

Two building blocks were already there and just not plugged together:

* The drift watcher deliberately follows an **anchorless** runtime row: if a row
  has neither a container nor a process name, it writes the served model (and
  the context window) into the row. The code literally says
  *"drift IS the feature"* (`runtime_watcher._served_answer_is_own`).
* The omp container re-reads the model name from a file on EVERY task
  (`launch-omp.sh` reads `omp.env`, the bridge respawns window 0 per task) — a
  container restart is not needed at all for a model change.

## Decision

**Per head box there is ONE "slot" runtime row. Agents hang there, not on the
recipe.** The row is the placeholder for whatever the box is currently serving;
the watcher and the switcher write into it WHAT that is.

Concretely:

1. **Explicit marker `runtimes.is_slot`** (migration 0194, BOOLEAN NOT NULL
   DEFAULT false). All special rules hang on this field, never on a runtime type
   and never on a convention.
2. **Contract of a slot row:** `runtime_type = "openai_compatible"`, NO
   `container_name`/`process_name`/`launch_command`/`stop_command`,
   `exclusive_memory = false`, `autostart_supported = false` — and it
   **keeps its `host_id`** (the head box).
3. **Exclusions everywhere `is_slot` applies:** never an instance of a recipe
   (`recipe_matches_runtime`), never an occupation of a box
   (`recipe_switcher._load_fleet`), never a displacement victim
   (`runtime_manager._ensure_exclusive_host`), never an autostart or
   auto-recovery target (`runtime_watcher._autostart_target`,
   `_maybe_auto_recover`); the drift watcher, in contrast, ALWAYS follows it
   (`_served_answer_is_own` → `True`), model as well as context window.
4. **Transition marker + immediate write:** `start_recipe_on_host` additionally
   sets the grace marker (`runtime_grace.mark_switching`) on the slot row of the
   head box and, after a successful start, writes model and window into it
   immediately.
5. **Readiness gate:** `dispatch_delivery._check_runtime_readiness` defers
   delivery as long as the slot row is in grace or the last probe saw
   `reachable = false` — with event `dispatch.deferred_runtime_loading` and a
   warning after 45 minutes. The age comes from a **separate per-task wait
   counter** (`mc:dispatch:defer:<task_id>`), not from the grace marker: that
   lives only 20 minutes, so the warning would never have fired. The same
   counter throttles the event to at most one every 5 minutes.
6. **Reload instead of restart:** `runtime_propagation._sync_one` re-renders the
   omp configuration INSIDE the container (`docker exec … render-omp-config.sh`);
   `docker restart` stays the fallback.
   **Follow-up 2026-09-06:** The exec brings the values ALONG
   (`-e OPENAI_BASE_URL=… -e OPENAI_MODEL=…` from `build_runtime_env`, plus
   `--no-bootstrap`). Without them the script fetched them itself — and its
   `curl` did not send the bootstrap key (HTTP 401), so every reload ended with
   "no model known" and fell back to the restart. The script now sends the
   header as well and names the HTTP code; the values still come from the same
   source as at container start. The fallback restart waits for omp
   `HEALTH_TIMEOUT_RESTART_OMP` (90 s) like the switcher, and an abandoned sync
   gets a lockout period of 15 minutes — otherwise the watcher flags again every
   round and restarts the container every time ("failed (8/3)").
7. **No crash loop without a model:** the agent entrypoints no longer abort
   immediately when `OPENAI_MODEL` is missing, but ask the bootstrap again for up
   to 30 minutes.
8. **Data is instance matter:** the migration creates NO rows. The backend start
   runs `slot_runtimes.ensure_slot_runtimes()` (idempotent, like
   `repair_legacy_sparkrun_rows`) and rebinds the cli-bridge agents of the box.
   Way back: `backend/scripts/slot_rollback.py` **plus** the switch
   `SLOT_RUNTIMES_ENABLED=false` — without it the next backend start would
   create everything again, so the way back would only have held until the next
   deploy.
9. **A switch stays a switch, even when it takes long:** as long as the recipe
   instance is in grace, the watcher renews the marker of the slot row
   (`runtime_watcher._refresh_slot_grace`). Both markers thus die at the same
   time. Without it, an honest 30-minute cold start would fire
   `runtime.unreachable` for the slot row from minute 21.

## Why `host_id` stays (and does not become NULL)

The architecture review proposed `host_id = NULL`, because a slot row would then
automatically drop out of `_load_fleet`. Against this stands a harder finding:
`routers/internal.py` renders the long omp timers
(`OMP_TURN_IDLE_TIMEOUT = 1800`, `OMP_TASK_DEADLINE = 7200`) for
`openai_compatible` **only when `host_id` is set** — a boxless slot row would
fall back to the 300-second watchdog, exactly the killer that cut off long local
turns on 03/04 Sep. Also, "group: without box" in the UI would be a lie: the
row IS a box.

The price is that the exclusions must be built explicitly instead of resulting
from a NULL. That is exactly what `is_slot` is for.

## Rejected alternatives

**A — alias name (`--served-model-name spark`).** Every recipe additionally
serves under a fixed alias name, the agent always requests the alias.
Rejected: `agent_runtime_switch.select_probed_model` deliberately keeps a model
that is still being served — the alias would stick forever and a real switch
would never be detected again. Also, the database loses the model truth
(catalog, cost, badge only see "spark"), and every recipe would have to be
touched individually.

**C — MC as `/v1` proxy.** The backend accepts the requests and rewrites the
model name. Rejected: MC would become a single point of failure for every single
token output, with streaming latency over an additional Docker hop — and a
`/v1` path that does not exist today.

**"Bind the agent to the box" (`agents.host_id`).** Rejected: `agents` has no
`host_id` today; it would need a new column plus a resolution layer at every
place that currently reads `runtime_id`. And the obvious source "current recipe
of the box" (`hosts.autostart_recipe_slug`) is deliberately a delayed truth
(ADR-077/#422: it only follows the confirmed answer) — so unusable exactly in
the transition period this is about.

## Consequences

**Good**
* A recipe change no longer needs an agent runtime switch. The switch stays for
  what it was built for: another box, another cloud.
* Retired recipe rows can no longer take an agent into retirement with them.
* The catalog badge ("running") becomes more honest: the slot row no longer
  matches any recipe and therefore cannot colour a foreign row green.
* A task that falls into a loading window visibly waits instead of running into
  a dead model.

**Price / risks**
* From now on a switch flags ALL agents of the box for model reconciliation
  (previously one or two). That is why the in-container reload (point 6) is not
  a nicety but a prerequisite — `docker restart` with up to 60 s health wait per
  agent would be a quarter of an hour of downtime with six agents.
* If a slot row is deleted or switched off, all agents of the box are left
  without a runtime. Point 7 (no immediate abort in the entrypoint) turns this
  into waiting instead of a crash loop.
* The watcher now writes into a row on which many agents hang. The probe guard
  stays fully armed for all OTHER rows — only the slot row may follow.

**Way back — two steps**
1. `SLOT_RUNTIMES_ENABLED=false` into the `.env`, restart the backend. Without
   this step `ensure_slot_runtimes()` creates everything again at the next
   start.
2. `docker compose exec backend python -m scripts.slot_rollback` rebinds every
   agent to the recipe row of its box (preferably the running one, otherwise the
   one from the event `agent.slot_rebound`) and deletes the slot rows.
   `--dry-run` shows the plan, `--keep-rows` leaves the rows in place.

The script is **all or nothing**: if no target is found for even one agent, it
aborts before writing anything (exit code 2), and a slot row is only deleted if
it is demonstrably no longer referenced by any agent. The recipe rows
themselves are never touched, so nothing is lost.

## Addendum: vision pass-through (W3, 2026-09-06)

Verified finding (live, 2026-09-06): the engine (GLM-5.3-Flash EXL3 on the head
box, vLLM, `--limit-mm-per-prompt {"image":4,"video":1}`) answers images
correctly over the API — red test image → "Red". But omp in the container got a
`models.yml` WITHOUT an `input:` list (point 6, the in-container reload).
Without it the MC model counts as text-only for omp, and its resolution path
(`s.find(u => u.input.includes("image"))`, looked up with `grep` in the omp
binary `/usr/local/bin/omp` v18.1.10) falls back to a built-in, never
configured default vision model — `401 Incorrect API key
provided: sk-noauth` against api.openai.com instead of against our own box.

The slot reload path introduced by this ADR (point 6:
`render-omp-config.sh` in the running container) is also the right place for
this truth: a box serves a vision-capable recipe at times and not at others —
`runtimes.supports_vision` therefore follows the slot row just like model name
and context window (`slot_runtimes.write_slot_state`, migration 0196).

`build_runtime_env` (omp branch) carries the field along as `OMP_MODEL_INPUT`
(`text` or `text,image`) — the same channel as `OMP_CONTEXT_WINDOW`, no second
path. `render-omp-config.sh` renders from it `input: [text, image]` or
`[text]` in models.yml AND, via `omp config set` (omp does not respect the
config.yml itself, confirmed in-container, see entrypoint.sh),
`modelRoles.vision` (only if vision-capable) or `images.blockImages: true`
(otherwise). The latter is the actual lesson: leaving `modelRoles.vision` empty
is NOT enough — omp's own resolution path then searches across ALL registered
models for an image-capable one and still hits the built-in default provider.
`images.blockImages` is the FIRST check in the binary before any image
resolution; when set, omp rejects an image with its own clear error message
instead of sending the `sk-noauth` key externally.

Way back: `PATCH /runtimes/db/{slug}` with `supports_vision: false` (or roll
back migration 0196) — the next slot sync round renders
`images.blockImages: true` and the box honestly reports images as unsupported
again.
