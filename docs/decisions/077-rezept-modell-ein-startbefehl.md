# ADR-077 — One recipe model: engine · launch command · port · topology

**Status:** Accepted
**Date:** 2026-09-02
**Scope:** Backend/Runtime · Backend/DB · Backend/API · Frontend/Runtimes
**Supersedes:** ADR-059 (solo capability via `sparkrun list`; the process check from ADR-059 remains valid)
**Builds on:** ADR-036 (`runtimes.launch_command`), ADR-048 (host registry)

_Translated from German 2026-12; content unchanged._

## Context

Mission Control can start local models on GPU boxes. For this there is a
recipe switcher (a dropdown on the device tile and in the detail panel of the
`/runtimes` page). A *recipe* describes how a model is run.

The operator reported: **"I can't see my recipes."** The map of the code
(state before #388) showed three documented causes:

1. **The switcher was mute, not gone.** Both switchers showed recipes
   only if the runtime was "sparkrun-managed" (`routers/runtimes.py`,
   gate `sparkrun_managed` = launch command contains `sparkrun run`). sparkrun
   is a command-line wrapper (a helper program that starts vLLM containers).
   Recipes that run through their own `start.sh` therefore counted
   as "no recipe" and got no dropdown. On top of that there was a second gate:
   `GET /runtimes` skips disabled rows, and the tile needs
   at least one "ready" runtime before it shows a dropdown at all.
2. **Cluster table empty and with no write path.** `runtime_hosts` (which
   boxes belong to a runtime) was only read, never written.
   `runtimes.topology` was passed through but never evaluated anywhere. A
   second box was attached to no runtime and showed "no model of its own".
3. **A two-box recipe without a launch command.** The runtime of the cluster
   recipe had an empty `launch_command`. So MC could never start it,
   and nobody said so.

Behind this was a model problem: recipes existed in **three places**
with three meanings — the sparkrun registry (queried over SSH), the catalog
`local_recipes`, and templates in `services/launch_template.py`. The
sparkrun path depended on a single tool and a single device family.
For other MC users it was worthless, and for the operator it blocked
everything that was not sparkrun.

**Operator requirement (specification v2, 2026-09-02):** Show all approved
recipes and make them startable, including two-box clusters, as a
**generic core function** of MC. No hardcoding to devices or models. Every
MC user must be able to use cluster recipes with their own boxes.

Contract: `docs/plans/2026-09-02-rezept-umschalter-vertrag.md` (P0 + P1).

## Decision

There is **one** recipe model. A recipe = **engine · launch command (required) ·
port · topology (number of boxes)**.

1. **sparkrun is no longer a concept.** No `sparkrun_managed` gate, no
   separate switcher, no registry query via `uvx sparkrun list`, no
   `switch_recipe`. A sparkrun recipe is an ordinary launch command
   (`uvx sparkrun run …`). `services/sparkrun_manager.py` and
   `POST /runtimes/{id}/switch-recipe` are removed. Old catalog rows with
   `engine=sparkrun` are **converted at startup, never deleted**
   (`services/local_registry.repair_legacy_sparkrun_rows`, called in the
   lifespan of `main.py`). Runtime rows with `uvx sparkrun run` in the launch
   command stay unchanged: they were always ordinary Docker starts.
2. **Topology on the recipe, not devices.** `local_recipes.topology` =
   `{"nodes": 1|2}` and `local_recipes.port` (migration `0191`, both nullable,
   NULL = 1 box, as before). The recipe only says **how many** boxes it
   needs. **Which** boxes they are is stated on the instance: `runtimes.host_id`
   = head (the box MC talks to), `runtime_hosts` = members. When an instance
   is created, `topology` is copied from the catalog and extended with
   `recipe_slug` as a back reference.
3. **The launch command is required** — in the router, not as a DB `NOT NULL`
   (`routers/runtimes.py::_require_launch_command`). The rule applies to
   enabled, host-bound runtimes of the command-driven engines
   (`vllm_docker`, `llamacpp_docker`, `ssh_process`). Cloud runtimes and
   LM Studio (starts via `lms load`) are untouched. Existing rows
   without a command stay readable, but are not startable and say so:
   "Startbefehl fehlt" (launch command missing).
4. **One interface for both switchers:**
   `GET /api/v1/hosts/{host_id}/recipes` (`routers/host_recipes.py`,
   logic in `services/recipe_switcher.py`). The backend computes everything
   **ready to use**: `fit` (`solo`/`duo`/`none`), `startable`, `running` (live
   health probe on the head, never guessed), `reason` as a **sentence** in
   plain language, `busy_hosts`, `candidate_workers`. Order: running, then
   startable, then grey. **The UI computes nothing itself** — device tile and
   detail panel show the same list from the same source
   (`HostRecipeSwitcher.tsx`, replaces `SparkRecipeSwitcher.tsx`).
5. **No new multi-host start code.** MC only talks to the head.
   `POST /api/v1/hosts/{host_id}/recipes/{slug}/start` only composes what
   exists: create the instance (same fields as the box wizard), then
   `runtime_manager.start_runtime` (SSH, `nohup bash -lc <launch_command>`,
   verification via the container label `mc.runtime.slug`, displacement via
   `exclusive_memory`). Two-box recipes orchestrate their worker **themselves**
   (their `start.sh` pulls in the second box via SSH, controlled via
   `HEAD_IP`/`WORKER_IP`). `runtime_hosts` serves display and conflict checks,
   not the start. In P1 a duo start answers honestly with 409
   "Zweibox-Start kommt in Phase 3" (two-box start comes in phase 3).
6. **Device role head/worker** (P2, `hosts.role`) is only a preselection
   for the two-box case. Solo recipes ignore it: a one-box recipe runs
   on any free box.
7. **Generic.** No device data in the repo. The migration creates no data
   rows; which recipes and boxes an operator has lives in their
   database. Test data is called `box-a`/`box-b`/`recipe-x`.

**Deliberate deviation from the contract (rule 6):** Converted sparkrun rows
get engine `vllm_docker`, not `ssh_process` — provided a launch command
results (own `launch_template` or built from `recipe_ref`). Reason:
the wrapper creates a Docker container with the label `mc.runtime.slug`,
which is exactly what the `vllm_docker` lifecycle starts, verifies, and
displaces. `ssh_process` would have no engine default for the start and no
label verification. Only a sparkrun row **without** any command becomes
`ssh_process`: readable, honestly "Startbefehl fehlt" (launch command missing), nothing invented.

## Alternatives

- **Keep sparkrun as a third source** (catalog + sibling runtimes +
  `sparkrun list`): Description — the switcher would have read the catalog only
  *additionally*. → Rejected because two recipe concepts would have
  remained side by side, the UI would still have mixed two data paths,
  and a device without sparkrun would still have shown "no recipe". The
  operator explicitly dropped sparkrun as a concept.
- **Own MC orchestrator for two-box starts** (MC starts head and worker
  itself, via SSH on both boxes): Description — new start path via
  `runtime_hosts`, order worker → head in MC. → Rejected because the
  recipes can already do this themselves (`start.sh` orchestrates the worker) and MC
  would only rebuild what every recipe does differently. New
  multi-host code is the riskiest part; we do not need it.
- **Recipe binds fixed devices** (`topology` = list of concrete host slugs):
  Description — a recipe would know which boxes it runs on. → Rejected
  because it carries device data into the catalog, which lives in the repo as a seed, and
  because the same catalog entry means different boxes for every MC user. Put the number
  in the recipe, the devices on the instance.
- **Required field as DB `NOT NULL`** on `runtimes.launch_command`:
  Description — the database enforces the command. → Rejected because
  cloud runtimes and LM Studio legitimately have no command and the migration
  would have had to break existing rows or fill them with placeholders.
  The rule belongs where it can be explained: in the router, with
  a sentence as the answer.
- **Compute startability in the frontend** (as before with `solo_capable`,
  `sparkrun_managed`): → Rejected because frontend and backend repeatedly
  disagreed on runtime switching. One place computes, one shows.

## Consequences

### Positive
- **The complaint is resolved:** every approved catalog row appears in the
  switcher, regardless of how it starts. Grey always has a sentence.
- **One recipe concept** instead of three. New recipes are a catalog row with
  launch command, port, and number of boxes; no wrapper knowledge needed.
- **Generic and open-source ready:** no device, no model, no tool
  is hard-wired. A user with any two boxes can store
  two-box recipes.
- **No second lifecycle:** the recipe start calls the same
  `start_runtime` as the box wizard and the runtimes page. Displacement, label
  verification and the process check from ADR-059 remain in force.
- **Honest state:** "running" only on a passed health probe; a
  duo start in P1 is rejected instead of failing silently; a box without SSH
  says "MC can't start anything here".
- Less code: SSH registry query, GPU counting, TP override and the
  second switcher are gone.

### Negative
- **Two-box start is not there yet** (P3). Until then `fit: "duo"` is an
  announcement: the list shows it, the start button answers 409.
- **`hosts.role` is still missing** (P2). `candidate_workers[].role` is
  always `null` today; the field is already in the schema so that the UI
  does not have to be retrofitted later.
- **Exclusivity heuristic via `min_vram_gb`:** an instance created from the catalog
  gets `exclusive_memory = (min_vram_gb is not None)`. A recipe
  without a VRAM value therefore displaces nothing and is not displaced. That is
  an assumption, not knowledge; an explicit catalog field would be cleaner.
- **Conversion instead of deletion** means: old sparkrun rows now carry
  `vllm_docker` with a generated launch command. Whoever uninstalls the wrapper
  has catalog rows pointing to `uvx` — they then report an error at start,
  not before.
- **Port collision is only checked on the head** and only against running
  instances. P1 does not see two recipes with the same port on the worker box.
- **Launch-command requirement via router** means: an old row without a command
  can no longer be enabled or bound to a box until someone adds the command.
  That is intended, but it surprises on the first PATCH.
- The startup repair run is another lifespan step that runs on every
  backend start (idempotent, one SELECT on an empty result).

### Open (phase plan v2, concept 2026-09-02)
| Phase | Content | Status |
|---|---|---|
| P0 Data | `topology` + `port` on the catalog (migration 0191), fill in the catalog | ✅ #388 |
| P1 Visible + sparkrun out | one interface, both switchers, required launch command, conversion | ✅ Backend #388 · Frontend #381 |
| P2 Role + SSH | `hosts.role` (head/worker), box wizard captures role + SSH for each box | ✅ |
| P3 Duo start + autostart per box | Worker choice at start, MC writes the addresses into the recipe's `.env` (`env_file`/`env_map`, migration 0193), write path `runtime_hosts`, displacement across all members, autostart switch per box instead of blind revival | ✅ |
| P4 Preflight | RAM/disk check across all target boxes from telemetry | ✅ |

## P3 implementation (2026-09-04)

The two-box start is here, and with it a second decision that operations
forced: **autostart is a property of the box, not of the runtime.**

### What MC does on a duo start — and what it does not

MC still only talks to the head (rule 5 remains). Exactly three
steps are added, all in `services/recipe_switcher.start_recipe_on_host`:

1. **Choose worker.** The operator names a box (`POST …/start` with
   `{"worker_host_id"}`) or MC takes the first candidate from
   `candidate_workers` (worker role first, P2). No free box → 409 with
   a sentence, no half start.
2. **Write `.env`.** `services/recipe_env` renders the mapping from the
   catalog and writes it to the head via the one SSH primitive.
3. **Record membership.** `runtime_hosts` finally gets its write path:
   head rank 0, worker rank 1, idempotent (delete, then recreate).

After that the start goes through `runtime_manager.start_runtime` as always. No
new multi-host start code, no second lifecycle.

### Decision 1: placeholders instead of fixed key names

`local_recipes.env_map` is a flat mapping `{"ENV_KEY": "{placeholder}"}`
instead of two hard-wired names `HEAD_IP`/`WORKER_IP`. Allowed are
`{head_ip}` `{worker_ip}` (the SSH address), `{head_fabric_ip}`
`{worker_fabric_ip}` (the cluster cable, NULL falls back to the SSH address)
and `{head_ssh}` `{worker_ssh}` (`user@host`).

Reason: every recipe names its variables differently, and the address the
recipe needs is not always the same — over the cluster cable the
boxes talk to each other under different addresses than MC uses to talk to them. Two fixed names would have served exactly
one recipe. **No device name in the catalog:** the mapping only says
which ROLE goes into which key; which box that is is decided only
at start. An unknown placeholder is a 422 with a sentence, no silent
fallback — a cluster that touches the wrong box would be worse than one
that does not start at all.

If a two-box recipe lacks `env_file` or `env_map`, it is grey in the list
(`env_ready: false`) and a 422 at start. This is known without network access,
so it is checked before anything is touched.

### Decision 2: autostart per box replaces blind revival

`runtime_watcher._maybe_auto_recover` previously decided by engine type
(Docker yes, everything else never) and restarted everything that failed on a box.
Whoever wanted to prevent that — for example for a manual test on the box — had to
flip `runtimes.enabled`; a trick with side effects, and one that, during the
recipe comparison on 2026-09-04, started something in the middle of a measurement.

Now the box decides: `hosts.autostart_enabled` (default **off**) plus
`hosts.autostart_recipe_slug` (set on every recipe start, also on
solo). Off means: MC starts nothing at all on this box by itself. On
means: MC restarts exactly this one recipe — no other runtime on
the same box, even if it fails at the same time. The runtime ↔
recipe mapping is done by `recipe_matches_runtime`, the same one as everywhere else.

It remains **one** mechanism, no second one beside it: all thresholds (3 probes,
2 attempts, 15-minute cooldown, Redis claim, sibling check) apply
unchanged, and `settings.runtime_auto_recovery_enabled` remains the emergency off
above everything. What is new is only who is asked. Two consequences:

* The Docker lock falls, but only down to the engines that MC starts via a
  command (`vllm_docker`, `llamacpp_docker`, `ssh_process` — exactly the
  recipe engines). LM Studio and cloud stay out: there would be nothing
  to start there.
* A cluster instance is revived via `recipe_switcher.start_recipe_on_host`,
  not via `start_runtime` — otherwise its `.env` would still contain
  yesterday's address. The worker box comes from
  `runtimes.topology.worker_host_id`.

After every attempt, `autostart_last_attempt_at` and
`autostart_last_result` are stored on the box (a sentence for the tile), plus an
event `host.autostart_attempt`. The switch itself is operated via
`GET/PUT /api/v1/hosts/{host_id}/autostart` (read: anyone, switch: admin).
Turning it on without ever having started a recipe is a 422 with a
sentence instead of a switch that never does anything.

### Decision 3: displacement across the members, worker first

A box is also occupied by a cluster whose head stands elsewhere. Since
`runtime_hosts` is filled, the displacement has to see that, otherwise
the next solo start pulls the second box out from under a running cluster.
`runtime_manager.ensure_exclusive_host` therefore gets two additions:
an optional `host_id` (free THIS box, not the runtime's one) and a
look into `runtime_hosts`. For a box without memberships — today the
vast majority — nothing changes.

Order: **first the worker box, then the head** (which `start_runtime`
clears itself). The other way round, the head would briefly stand empty while the worker box still
holds the old model. And both only after both boxes have answered
via SSH — freeing one box and then noticing that the second is not
reachable at all would be the incident of 2026-09-03 writ large.

### Deliberate deviations

* **The order suggestion ".env before the instance" was swapped.** The
  instance (a DB row) is created before the first intervention on a box;
  it is needed to distinguish displacement from the own instance.
  The boxes are still only touched after all checks.
* **`candidate_workers` shows only boxes with SSH access.** A box that would be
  selectable in the dialog and rejected on click is exactly the
  dishonesty this ADR abolished.

### What P3 does not do

No boot signal from the node-agent (the probes suffice, ≈4.5 min), no
RAM/disk preflight across both boxes (P4), no switcher on the worker tile.

On P3, checked on 2026-09-02: The start script of the two-box recipe loads its
`.env` **before** the defaults (`set -a`, then `HEAD_IP="${HEAD_IP:-…}"`).
If the value is in the `.env`, the `.env` wins over the environment.
MC must therefore **write the two keys into the recipe's `.env`** (only these
two, idempotent), not pass them as environment variables.

## P4 implementation (2026-09-05) — the "preflight"

Up to P3 the switcher said nothing about the SIZE of a box. A
two-box recipe needs ~100 GiB per box; on a box that was too small or full, the start
failed only minutes later with a vLLM message — after MC
had long since displaced the running model. P4 reads the numbers from the
latest node-agent telemetry (`hosts.agent_telemetry`, contract
`routers/nodes.NodeTelemetry`) and judges BEFOREHAND: in the list
(`list_host_recipes`) and at start (`start_recipe_on_host`, before any
displacement). One function, one sentence — `evaluate_capacity` answers both
questions, so nobody gets two explanations for the same thing.

On a GB10 box, working memory = GPU memory (unified memory); therefore
`mem_total` is the right quantity for `min_vram_gb` (the `vram_*` fields
are null there). Calculation is in GiB and labelled "GB" — as in the
catalog and in the rest of the UI.

### The three rules

1. **Capacity — hard.** `mem_total` of every target box (head, for duo plus the
   chosen or first worker box) must reach `min_vram_gb`. Otherwise grey
   with a sentence and 409 at start: "Box 'box-a' hat 60 GB, Rezept braucht 100 GB." (box 'box-a' has 60 GB, recipe needs 100 GB.)
2. **Occupancy — soft.** If less is free than the recipe needs AND the
   start frees nothing there (no exclusive instance to displace), there is
   a warning (German literal `"Box 'box-a': nur 20 GB frei, Start kann am Speicher scheitern."` <!-- lang-de-ok -->, meaning: only 20 GB free, the start may fail on memory). It stays startable. If the start displaces an exclusive model, it
   frees the memory itself — then the warning would be wrong and is omitted.
3. **Disk — soft, only at the head.** Less free than `est_weights_gb` gives
   a notice, not a bar.

### What the preflight deliberately does NOT do

* **Without telemetry nothing is blocked.** A box without a heartbeat gets
  the notice `"Kapazität unbekannt (keine Telemetrie)"` (capacity unknown, no telemetry) <!-- lang-de-ok --> and stays startable.
  A bar without evidence would be worse than a late error — and it would
  disable every SSH box without a node-agent.
* **The disk never blocks.** The assignment foresaw a hard bar in case
  the weights are not yet on the box. MC cannot determine that today:
  there is no "installed" field on the catalog, and
  `hosts.agent_inventory` is a directory scan without recipe reference
  (`recipe_install.py` checks the disk itself via `df` and also only
  warns). A bar would be a guess — so it stays a notice. As soon as there is
  a reliable "is already there", this can become a bar.
* **It measures nothing itself.** No SSH, no `free`/`df` at runtime — only
  the latest heartbeat. That keeps the list fast and the start honest:
  stale numbers lead at most to a warning, never to a false bar.

### Response field

Every entry of the list additionally carries `capacity`:

```json
{"ok": true,
 "warnings": ["Box 'box-b': nur 30 GB frei, Start kann am Speicher scheitern."], <!-- lang-de-ok -->
 "boxes": [{"slug": "box-a", "mem_total_gb": 120.0, "mem_available_gb": 116.0, "disk_free_gb": 3200.0},
           {"slug": "box-b", "mem_total_gb": 120.0, "mem_available_gb": 30.0, "disk_free_gb": 3200.0}]}
```

`ok:false` means a hard violation; the sentence for it is in `reason` like any
other reason (the UI has exactly one place for bars). `HostRecipeSwitcher`
shows the warnings as hint text under the entry and once more
in the confirmation line — where the click happens.

## Addendum (2026-10-01) — Two-box installation and page cache per recipe

Occasion: a two-box recipe whose **installer** itself touches the second box
(image and weights onto both boxes) previously had to be prepared
by hand — `POST /local-registry/{slug}/install` knew only one
box, and the recipe's `.env` was only written by the start. For every other
MC user that meant: the recipe is in the catalog, but is not
installable. Operator rule: every model MC offers must be installable
on the boxes a user has entered in MC.

**What the installation now does for `topology.nodes >= 2`** (generic,
`recipe_switcher.plan_duo_install` + `routers/local_registry.install_recipe`):

1. **Choose the second box** — the named one (`worker_host_id` in the body) or the
   first other box with SSH access, `role=worker` first. Unlike at
   start, occupancy does not count: an installation displaces nothing.
2. **Write `.env` BEFORE the job starts** — same mapping
   (`env_map`), same upsert function with backup and read-back as at
   start. Only deviation: the installation may create the folder
   (`create_dir`), because the clone does not exist yet. A start never
   creates a folder.
3. **Placeholders in the `install_template`** — `{worker_ssh}` & co. (the same
   six address placeholders as in `env_map`). Only the install template knows
   them; a `launch_template` stays box-neutral (rule 5).
4. **Check disk on both boxes** (warning, no bar — as before).

New in `env_map`: the placeholder **`{port}`** (port of the instance or of the
recipe), because some cluster scripts read their port only from the `.env`.
`src_dir` cannot be redirected for two-box recipes (422): `env_file`
is a fixed path in the catalog.

Single-box installations remain unchanged (no `.env` writing, same
command — test `test_a_single_box_install_is_unchanged`).

**Page cache per recipe** (`local_recipes.drop_page_cache` →
`runtimes.drop_page_cache`, migration 0210, default `true`): the
memory preparation before the start (empty the page cache, `mc-cache-dropper`,
lower the watermark) suits vLLM, which sizes its KV cache from MemFree. An
engine that itself counts freeable cache as available (TensorFold)
gains nothing from it. A recipe with `drop_page_cache: false` therefore gets
neither drop nor dropper nor watermark — only the wait for
MemAvailable remains (it only reads). The instance inherits the field on creation.

First recipe on this path: `glm53-flash-exl3-tensorfold` (seed).

*Correction (2026-10-18):* On the real deploy from scratch, the opposite showed up twice —
right after the download (~176 GB) `start.sh` found too little
MemAvailable and started with ~224k instead of 1M context; only a cache drop helped.
The TensorFold recipe is therefore set to `drop_page_cache: true`. The switch
remains for engines that really count the cache as free themselves. Same
day: recipe measured on 2× GB10 → `gb10_validated: true`. The installation
also hands files of the recipe in the HF cache that belong to root (leftovers of a
container download as root) back to the box user before `prepare.sh` (delete
stale locks, the rest via a one-off container, without sudo). This does not change existing
recipe rows (the seed only inserts).

## References

- Affected files:
  `backend/app/models/local_recipe.py` (`ENGINES`, `LEGACY_ENGINE_SPARKRUN`, `topology`, `port`),
  `backend/alembic/versions/0191_recipe_topology_port.py`,
  `backend/app/services/recipe_switcher.py` (`list_host_recipes`, `start_recipe_on_host`, `build_runtime_from_recipe`, reasons as sentences),
  `backend/app/services/local_registry.py` (`normalise_legacy_engine`, `repair_legacy_sparkrun_rows`, `RecipeSpec.normalised`),
  `backend/app/routers/host_recipes.py`,
  `backend/app/routers/runtimes.py` (`_require_launch_command`, `LAUNCH_COMMAND_REQUIRED`),
  `backend/app/main.py` (router registration, startup repair),
  `frontend-v2/src/components/shared/HostRecipeSwitcher.tsx`, `frontend-v2/src/lib/api.ts` (`hosts/{id}/recipes`)
- Removed: `backend/app/services/sparkrun_manager.py`, `POST /runtimes/{id}/switch-recipe`,
  `sparkrun_managed` gate, `frontend-v2/src/components/shared/SparkRecipeSwitcher.tsx`
- Commits: `3c839843` — feat(rezepte): ein Rezept-Modell — Katalog mit Topologie/Port, Umschalter-API, sparkrun-Rückbau (P0/P1 Backend) (#388); Frontend #381 <!-- lang-de-ok -->
- Contract: `docs/plans/2026-09-02-rezept-umschalter-vertrag.md`
- Related ADRs: ADR-036 (`launch_command`, becomes required here), ADR-048 (host registry, `resolved_host_from_row`),
  ADR-054 ("Engine leads, MC follows" — `running` only from the probe), ADR-059 (superseded; process check `verify_spark_vllm_process_started` remains), ADR-057 (Engine Control)
- P3 (2026-09-04): `backend/alembic/versions/0193_p3_duo_autostart.py`,
  `backend/app/services/recipe_env.py` (`render_env_map`, `upsert_env_file`),
  `backend/app/services/recipe_switcher.py` (`start_recipe_on_host` with `worker_host_id`,
  `set_runtime_members`, `duo_worker_candidates`, `recipe_env_ready`, `FleetState`),
  `backend/app/services/runtime_manager.py` (`ensure_exclusive_host(host_id=…)` + `runtime_hosts`),
  `backend/app/services/runtime_watcher.py` (`_autostart_target`, `_autostart_start`,
  `_record_autostart_attempt`), `backend/app/routers/hosts.py` (`GET/PUT /{host_id}/autostart`),
  `backend/app/routers/host_recipes.py` (body `{"worker_host_id"}`),
  `backend/app/models/host.py` + `backend/app/models/local_recipe.py`,
  tests: `backend/tests/test_recipe_switcher_p3.py`
- P4 (2026-09-05): `backend/app/services/recipe_switcher.py` (`box_capacity`, `evaluate_capacity`,
  `boxes_freed_by_start`, `_capacity_targets`, sentences `reason_box_too_small` / `warn_*`),
  `frontend-v2/src/components/shared/HostRecipeSwitcher.tsx` (`capacityWarnings`),
  `frontend-v2/src/lib/types.ts` (`HostRecipeCapacity`),
  tests: `backend/tests/test_recipe_switcher_p4.py`,
  `frontend-v2/src/components/shared/__tests__/HostRecipeSwitcher.capacity.test.tsx`
- Skill for new recipes: the `mc-recipe-integration` skill (`SKILL.md` in the operator's skills directory)

## Addendum (2026-10-18) — Shipped recipes follow the catalog

**Gap:** `seed_local_recipes` only inserts. A fix to a shipped
recipe (new `install_template`, `drop_page_cache`, `gb10_validated`) therefore
never reached an existing installation — whoever updated MC
kept the old install and start template.

**Decision (without schema change):**

1. **Catch-up at start** (`local_registry.sync_builtin_recipes`, directly
   after seed and legacy repair): a row with `source_registry='builtin'`
   is brought to the catalog state if its content matches a version
   that the catalog has shipped before.
2. **"Shipped" is a list in the repo**, not a column:
   `backend/config/local-recipes.shipped.json` holds per recipe the
   fingerprints (SHA-256 of the catalog fields) of all shipped versions,
   generated retroactively from the Git history (`backend/scripts/record_shipped_recipes.py`).
   A test fails if the current catalog version is missing. Fields at
   their default value do not count — a new optional field does not change
   an old fingerprint. `enabled` never counts.
   Why no "last seeded" column: it would have had no value for the already existing
   rows — exactly the ones this is about.
3. **Locally changed = any other content.** This row stays unchanged;
   MC reports it in the log and once per catalog version as an activity
   (`local_model.catalog_update_kept_local`, "catalog has a newer version,
   local edits kept"). Rows that a registry has taken over
   (`source_registry` ≠ `builtin`) are not touched by the sync.
4. **Never delete:** a recipe that has left the catalog keeps its row.
5. **Instances follow `drop_page_cache`:** a runtime with the back reference
   `topology.recipe_slug` that still carries the old recipe value gets
   the new one (also applies to a registry refresh). In MC the field cannot be set
   on the instance; a differing value counts as set by hand
   and stays. Slot rows remain untouched. Other copied fields
   (launch command, vision) deliberately do not follow yet.
6. **Short text per UI language:** optional catalog field `summary`
   (`{"en": …, "de": …}`, one to two sentences). The deploy dialog shows the
   language of the UI; the long English `description` stays under
   "Details". Without a column: the text comes directly from the shipped
   catalog, only for `builtin` rows. Older MCs ignore the field
   (`RecipeSpec`, `extra="ignore"`).

**How does the user change this later (ADR-093)?** Not yet in the
UI: resetting a locally changed row to the catalog state
is only possible via the database today. A "Take catalog state" button is
the open gap.

Tests: `backend/tests/test_local_registry_catalog_sync.py`.
