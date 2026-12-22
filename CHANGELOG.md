# Changelog

All notable changes to Argyelan are documented here. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions
follow [SemVer](https://semver.org/) with a `0.x` "expect movement" caveat.

## [Unreleased]

- The interface starts in English for everyone; before, a first visit followed
  the browser language. The sign-in page now has a switch for English and German.
- New sign-in page: the name, two fields, one button. A refused sign-in now
  shows a clear sentence in the language of the page instead of the raw server
  answer.
- The product is now called **Argyelan** (was Mission Control): app title,
  installer, UI texts, README and handbook. `NEXT_PUBLIC_BRAND` still overrides
  the name shown in the app.
- Fix: when a chat message could not be sent, its text is put back into the
  field, in front of anything typed since. Before, it was lost outside a new chat.
- The repository is now `argyelan-ai/argyelan` (was `argyelan-ai/mission-control`),
  see ADR-116. GitHub redirects old links, clones and the install command.
  Installs on v0.3.1 no longer show the "new version" banner; update them with
  the install command and `--update`. Folder names, the `mc` CLI and the
  compose project do not change.
- Fix: "Wake" no longer says "Waking…" when the wake helper on the Mac is not
  running. The helper (`scripts/porsche-wake-watcher.py`) now leaves a
  heartbeat on every run; without a fresh one both wake routes answer 503 and
  the box card and the runtime detail say "Not woken: the wake helper on the
  Mac is not running." The helper no longer wakes a request older than
  5 minutes, and its launchd plist runs it from the stable checkout
  `~/.mc/checkouts/mission-control`. Waking from the runtime detail is
  operator-only now, like the box card. **Update the helper together with the
  backend** — an old helper writes no heartbeat, so waking reports it as down.
  The 503 says why (`detail.reason`: `no_heartbeat`, `heartbeat_stale`,
  `request_waiting`), and the helper runs on the Mac's own Python 3.9.
- Release gate: `release.yml` now waits for a maintainer's approval
  (environment `release` with a required reviewer) after the images are
  verified, signs every image by digest with cosign keyless, promotes exactly
  the signed digests and then checks them with the update engine's own
  verifier. A run stops before signing when the `release` environment has no
  required reviewer. One-time repository setup (environment + tag-creation
  rule): `docs/setup/releasing.md`. New `scripts/mc_update_verify.py`
  (published non-prerelease releases only, no git-tag fallback; signature via a
  cosign container pinned by digest; digest, `revision` label and
  architecture checks) — the self-update engine (ADR-094) uses it; nothing
  calls it on a user's machine yet.
- Feature: `./install.sh --update` on the stable channel is the door to the
  update engine (`scripts/mc_update.py`, ADR-094) — the steps the Settings
  button will take, with the engine's own lines in the terminal: wait for
  running work, download only Mission Control's images, back up, switch, prove
  the new version (healthy, right images, version, schema) or go back on its
  own. New: `./install.sh --resume` finishes an interrupted update,
  `./install.sh --rollback` (asks first; `--yes` unattended) undoes the last
  one. An unfinished run is found before anything restarts the stack. Needs
  `python3` 3.9+ (checked with the other prerequisites; `MC_PYTHON` picks
  another). Behaviour changes on stable: `--no-backup` and
  `--ignore-running-tasks` are refused (edge only); "already on the latest
  release" no longer re-pulls and restarts; when the GitHub release list is
  unreachable the update stops instead of guessing from git tags (pick one
  with `--version`). The edge channel keeps the installer's own path.
- Feature: `./backup.sh preupdate` writes the backup an update takes right
  before it switches versions — database, a plain pins file (tag, commit,
  schema, image tags) and the encrypted `.env` when a passphrase is set, no
  `~/.mc` archive — under its own prefix `mc_backup_preupdate_*`. The daily
  rotation never removes these; they keep their own: newest 3, at most 14
  days. `./backup.sh restore … --keep-env` leaves `.env` untouched.
- Feature (update engine, not reachable from the UI yet): when an update fails
  after the database changed — new schema, a migration chain that stopped
  half-way, or no readable schema — the engine stops `backend` and
  `mc-worker`, restores its own pre-update backup and only then starts the
  previous version (ADR-094 rule R2). Only the latest update can be undone.
- New (off by default): the backend side of updating MC from Settings →
  System — `/api/v1/system/update/*` (preflight, start, status, rollback,
  resume, history; admin only, start and rollback need the password again).
  It stays off until `MC_SELF_UPDATE_ENABLED=true`; `MC_UPDATE_MANAGED=deploy`
  keeps it off for good (`409`). While an update runs MC hands out no new work
  (tasks, group-chat and loop rounds, scheduled jobs) and catches up held-back
  dispatches and jobs afterwards. Migration `0219` adds `system_state`,
  `system_updates` and the function `update_running_work()`.
- Fix: the installer's closing lines (and the browser it opens) lead to the
  setup wizard at `/setup` instead of `scripts/demo-seed.py` and
  `docs/setup/first-agent.md` — the wizard covers both.
- Fix: `install.sh --update` tells the truth. It backs up with `./backup.sh`
  before switching (and stops when that fails; `--no-backup` skips it on
  purpose), stops when tasks are in progress and no terminal can confirm
  (`--ignore-running-tasks`), waits for `/health` past the backend's 5-minute
  start period, and says "Update complete" only when the backend is healthy.
  Otherwise it says "Update failed" with the backup file and the commands back.
  Behaviour change: with the database stopped, `--update` now stops (the
  backup needs it) instead of starting the stack — start it with
  `docker compose up -d db` or pass `--no-backup`.
- Fix: `backup.sh restore` checks the archive (gzip, pg_dump header and
  completion marker, tar) **before** it changes anything, saves the current
  state as a `pre-restore` backup, stops `backend` **and** `mc-worker`, and
  loads the dump in one transaction. A damaged archive is never picked as
  "the newest" — the newest valid pair is used instead.
- Fix: backups are private (`umask 077`: files 600, folder 700), a failing
  `~/.mc` archive is reported instead of silently skipped, half-written files
  never look like finished backups, and a backup refuses to start when the
  disk cannot hold another one and still keep `MC_BACKUP_MIN_FREE_MB`
  (default 5120) free — also on the very first run.
- Fix: `restore` puts `~/.mc` back with the file modes from the archive, not
  with the script's private `umask` (other containers keep reading shared
  files). A relative `restore <file>` is read from where you stand.
- Change: backups go to `MC_BACKUP_DIR` (default `$HOME/mc-backups`, outside
  the repo and `~/.mc`) and keep `MC_BACKUP_KEEP` daily runs (default 7, was
  4). Existing `./backups` stay readable for `list` and `restore` and count
  towards `MC_BACKUP_KEEP`, so their oldest daily backups are rotated away
  once enough newer ones exist (the disk use does not double after the
  upgrade). A `backup.sh` started from another copy with an install as the
  working directory (older schedules) uses that install's `.env` and
  `./backups`; `MC_INSTALL_DIR` sets it explicitly. New:
  `./backup.sh list [--full]` and `./backup.sh dir`.
  4). Existing `./backups` stay readable for `list` and `restore` and are not
  rotated. New: `./backup.sh list [--full]` and `./backup.sh dir`.
- New: `.env` goes into the backup **encrypted** (openssl AES-256, PBKDF2)
  with a passphrase from `MC_BACKUP_PASSPHRASE`, `MC_BACKUP_PASSPHRASE_FILE`
  or a prompt. Without a passphrase `.env` is left out and the run says so.
  Restore decrypts it before changing anything (wrong passphrase → nothing
  changed), keeps the current `.env` as `.env.backup-pre-restore-<time>`,
  rewrites `.env` in place and aligns the database password with it.

## [0.3.1] - 2026-10-17

- Fix: `scripts/build-agent-images.sh --sync-only` runs without a `.env` —
  the release build in a fresh checkout stopped with exit 2 before any image
  was built.

`v0.3.0` was tagged but its image build failed before any image existed; it
was never published (no images, no GitHub release). Tags are protected, so
the fix ships as 0.3.1. Everything below is part of 0.3.1.

## [0.3.0] - 2026-10-17 (not released)

The release behind the new README: Mission Control as **a phone remote for
coding agents on your own models**, and a fresh install that works again
from zero on Linux, macOS and a Raspberry Pi.

### Highlights
- **The chat is your remote control** (ADR-090): live tool output and a diff
  per edit, a Changes panel with Revert / Commit / Open PR, the agent's todo
  list as the task checklist, tool screenshots, **question cards** and **plan
  mode** for omp agents (ask → tap → it continues; plans wait for approval).
- **One-click DGX Spark recipe**: GLM-5.3-Flash (EXL3 4-bit, TensorFold) on
  two boxes from the Runtimes page; switch lock while serving; credits in
  `CREDITS.md`.
- **Optional live voice in the chat** (preview, ADR-091): talk to the agent,
  stop it by voice, a daily budget, silence and max-length hang-up, cost in
  Insights.
- **Fresh install fixed** (ADR-092): the installer installs the latest
  release — code and prebuilt images of the same version, amd64 and arm64;
  prerequisites checked in one pass; headless servers get the first admin
  in the terminal before MC is opened to the network; Linux runs as your own
  user id (`PUID`/`PGID`); the setup wizard opens by itself after the first
  login; release images are verified before they are tagged.

### Security
- The host helper (`cli-bridge.py`) listens on `127.0.0.1` only and requires
  a shared token (HTTP and WebSocket).
- SSH host keys are pinned on first use; a changed key is refused before any
  password is sent.
- 422 validation errors no longer echo the submitted input (passwords,
  tokens, credentials).
- The login screen no longer shows a fixed location.

### Upgrade notes
- Existing installs: update with
  `curl -fsSL https://raw.githubusercontent.com/argyelan-ai/mission-control/main/install.sh | bash -s -- --update`.
  Migrations run on start (up to `0216`).
- After updating, reinstall the host helper once: `make bridge-install`
  (it replaces an older hand-made service and creates the token).
- One-off commands into the backend now need `-u mcuser`
  (`docker compose exec -u mcuser backend …`).

### Further changes since 0.2.0

### Added
- **Disk preflight in front of every build, plus a watchdog that reports
  before the disk hits 95 %.** `docker system df` measured 75.8 GB of build
  cache — Docker never garbage-collects it on its own — and
  `docker compose up --build` then died mid-layer-write with a raw
  "no space left on device", after minutes of work and with nothing pointing
  at the cause. Every build path (`make up/build/build-dev`, `install.sh`,
  `scripts/start-all.sh --build`, `scripts/build-agent-images.sh`,
  `scripts/vault-cleanup-orchestrate.py`, the backend's compose recreate
  paths) now runs `docker/shared/disk-preflight.sh` first and refuses below
  the threshold with both numbers, the variable that set it, and the fix in
  the message; after a SUCCESSFUL build it bounds the build cache with
  `docker builder prune --keep-storage`. An unreadable `df` never blocks a
  build (unknown is not zero). Thresholds come from the project's config path
  (`BUILD_MIN_FREE_GB` / `BUILD_CACHE_KEEP_GB` / `DISK_WATCHDOG_PERCENT`),
  never hardcoded. The watchdog **reports only** — it never deletes anything
  and never changes a status; it fires at `DISK_WATCHDOG_PERCENT` (default
  95) with `severity=critical` (a `warning` would wait up to 30 minutes in
  the Discord digest) and is deduped per threshold via Redis.
- **Lead-escalation second stage.** A stage-1 lead message
  (`watchdog_notify` from the silent-card watchdog, `blocker_lead_notify`
  from blocker lead-triage) that got no Board-Lead reaction for 30
  minutes is reported to the operator — exactly once per silent phase.
  "Reaction" is explicit: a Lead-authored comment on the card or a
  Lead-authored status change after the message. Report-only: pending
  `lead_escalation` approval + push, no status change, no new schema.
- **Silent-card watchdog.** Cards in `in_progress` or `waiting` with no
  agent turn and no (non-system) comment for 30 minutes are reported once
  to the Board Lead via `watchdog_notify`. Status is never auto-changed.
  One message per silent phase (DB-dedup, not a Redis TTL).
- **ACP is an omp-harness property (ADR-084, supersedes ADR-081).** The
  driver decision moved from the `OMP_ACP_AGENT_SLUGS` name list to
  `harness_compat.omp_driver_for(harness)` — every omp agent, including one
  created minutes ago, runs the ACP path. The single rollback knob is
  `OMP_DRIVER_DEFAULT=native` (whole fleet); a per-service
  `OMP_DRIVER=native` entry still survives re-rendering. New
  `HARNESS_CAPABILITIES` matrix consolidates the scattered per-harness
  conditions (hooks/statusLine, shared-mcp, host launcher, plugin/skill
  support), and switching to a pluginless harness now warns visibly in the
  switch result. Tier-2 recovery skips omp/ACP agents via the harness, the
  explicit `RECOVERY_TIER2_SKIP_AGENT_SLUGS` opt-out stays for host agents.

### Changed
- **Security: terminals, the plugin shell and typing into a live agent
  session are admin-only.** Before, any logged-in user of any role (viewer
  included) could open an agent container or host-agent terminal, the plugin
  shell, or type text/keys into an agent's tmux pane through the Sessions
  chat — all of it command execution on the box. The WebSockets
  (`/agents/{id}/terminal`, `/agents/{id}/terminal/ws`,
  `/agents/{id}/terminal/{task_id}/ws`, `/host-agents/{id}/terminal`,
  `/plugins/shell/ws`) now close with **4003** for non-admins (4001 stays
  "not logged in"); the HTTP endpoints (`POST /agents/{id}/terminal/{task_id}/input`,
  `DELETE /agents/{id}/terminal/{task_id}`, `POST|DELETE /plugins/shell`,
  `POST /agents/{id}/chat/input|keys|effort`) answer **403**. Shared helpers
  `auth.has_role` / `auth.authorize_websocket` sit next to `require_role`.
  Reading stays open: chat history, session lists and the view-only browser
  live stream are unchanged. `DELETE /plugins/shell` was shadowed by the
  catch-all `DELETE /plugins/{plugin_key:path}` (it reached
  `remove_plugin("shell")`); the shell routes are now registered first. No
  agent or service token calls any of these endpoints, so no exception was
  needed. The UI shows a short hint (EN/DE) instead of the terminal, the
  plugin shell and the chat composer for non-admins. Plugin keys in
  `POST /plugins/install`, `POST /plugins/{key}/update` and
  `DELETE /plugins/{key}` must now look like `name@marketplace` (400
  otherwise): a key like `shell%23` was cut at the `#` on its way to the
  bridge and started/stopped the plugin shell on the plain login. Scope: this
  gates terminals, the plugin shell and keystrokes only. Plugin
  install/update/remove, agent provisioning and container/host-agent
  start/stop/restart still run on the plain login (follow-up).
- **Your agent fleet leaves version control.**
  `docker/docker-compose.agents.yml` describes your machine — agent names,
  project references, mount paths — and Mission Control rewrites it while it
  runs. It sat in the repo anyway, so every commit published its author's
  fleet. Shipped from now on is the agent-free template
  `docker/docker-compose.agents.example.yml`; `setup.sh` makes your copy from
  it, and the copy is git-ignored.

  **Upgrade note for existing installs (one time, required):** a plain
  `git pull` either deletes your file without a word or refuses to run — so
  `./install.sh --update` on the installer you currently have stops at the
  pull. Carry your fleet across by hand once:

  ```bash
  cp docker/docker-compose.agents.yml ../my-agent-fleet.yml
  git checkout -- docker/docker-compose.agents.yml
  git pull --ff-only
  cp ../my-agent-fleet.yml docker/docker-compose.agents.yml
  ```

  Your hand-added mounts survive that; the renderer would not have recreated
  them. From then on `./install.sh --update` wraps every pull in
  `scripts/migrate-agents-yml.sh save` / `restore` and you never think about
  it again. Details: [docs/setup/updating.md](docs/setup/updating.md).
- **The file indexer no longer holds a database transaction while it walks
  the filesystem.** The periodic walk (every 600 s, all `~/.mc` roots) used
  to run inside one session — measured on 2026-09-14 as the oldest open
  transaction in the database (1789 s; a backend restart alone did not clear
  it, the worker had to die too). The walk now runs with no session open and
  writes in short committed batches (longest open transaction on the same
  data set: 33.8 s → 0.7 s). Its 50 000-entry cap comes with a real
  exclusion list (build/test noise: `target`, `venv`, `.pytest_cache`,
  `.gradle`, `out`, coverage caches, `*.egg-info`, …, matched
  case-insensitively) so the cap is not hit every round by counting noise —
  and if it is hit, the warning fires once per state with the count and the
  root instead of an identical line every 600 s.

### Removed
- **Board groups are gone — migration `0209_drop_board_groups` DROPS the
  `board_groups` table and the column `boards.board_group_id`.** Board groups
  had an API (`/api/v1/board-groups*`) but no page, script or row. Removed in
  the same change, all without a caller: phase create/edit/delete
  (`POST /api/v1/projects/{id}/phases`, `PATCH`/`DELETE
  /api/v1/projects/{id}/phases/{phase_id}` — listing and completing phases
  stay), the board-scoped approval list `GET /api/v1/boards/{id}/approvals`
  (the inbox reads `/api/v1/approvals`), and the two board SSE streams
  `/api/v1/boards/{id}/tasks/stream` and `/api/v1/boards/{id}/memory/stream`
  (no page subscribed; the other live streams are unchanged). Frontend: the
  unused `api.boardGroups`, `api.approvals.boardList`, `sseUrls.tasks/memory`
  helpers and the `boardGroups` store field. **If your installation uses
  board groups, dump `board_groups` before upgrading**; the downgrade
  recreates the table and column empty.
- **Small API leftovers without a caller.** `GET /api/v1/cli-sessions`,
  `POST /api/v1/cli-sessions/restart` and `GET
  /api/v1/docker-sessions/{agent_id}/state` (old CLI-session tracking; the
  sessions sidebar reads container state from `/docker-sessions/agents`),
  the research router `/api/v1/research*` (its planner flow was disabled in
  April) and `GET /api/v1/agents/runtime-status`. The matching unused client
  helpers (`api.research`, `api.cliSessions.list/restart`) went too. No
  tables change.
- **GitHub webhooks, agent meetings and the Discord channel API are gone —
  migration `0208_drop_webhooks_meetings` DROPS their tables.** None of the
  three had a caller left: the webhook receiver (`/api/v1/webhooks/github/*`,
  `/api/v1/webhooks/local/push`) was never wired to a registration UI, the
  meetings (`/api/v1/meetings*`) were superseded by the group chat
  (ADR-075), and the Discord channel/guild config API (`/api/v1/discord/*`)
  had no page. Also removed: the scheduler's `run_meeting` action (the
  schedule API could no longer create it), the unused meeting summaries in
  the task context, the `/agents/{id}/discord-channel` redirects, the Caddy
  403 block for the local webhook path and the unused `api.meetings` /
  `api.discord` client helpers. Dropped: `webhook_payloads`, `webhooks`,
  `agent_meeting_messages`, `agent_meetings`, `discord_config`.
  **Discord notifications keep working**: set `DISCORD_GUILD_ID` (and
  optionally `DISCORD_CATEGORY_ID`) in `.env` — the runtime `discord_config`
  row is no longer read. If a local git `post-commit` hook posts to
  `/api/v1/webhooks/local/push`, it now gets a 404; remove that call. **If
  your installation still holds data in these tables, dump them before
  upgrading** (`pg_dump -t <table>`); the downgrade recreates the schema
  empty.
- **Workflows, automations and playbooks are gone — migration
  `0207_drop_workflow_tables` DROPS their tables.** The old execution path
  next to the task pipeline (ADR-051: functionally dead since the gateway
  sunset) had no page, script or scheduled caller left. Removed: the
  `/api/v1/playbooks*` (incl. the guided setup), `/api/v1/automations*` and
  `/api/v1/workflows*` routers with their services (workflow engine,
  renderer, validator, delivery, playbook catalog and skill-pack seeder),
  the scheduler's workflow triggers and the unused `api.playbooks` /
  `api.automations` client helpers. Dropped: `automations`,
  `playbook_versions`, `playbooks`, `workflow_step_runs`, `workflow_runs`,
  `workflow_template_versions`, `workflow_templates`; the FK constraints
  `skill_candidates.playbook_id/automation_id` (and on older installs
  `skill_runs.source_workflow_run_id/playbook_id/automation_id`) go with them,
  the columns stay. **If your installation still holds data in these tables,
  dump them before upgrading** (`pg_dump -t <table>`); the downgrade recreates
  the schema empty. The skill lab (`/api/v1/skill-lab/*`, `skill_candidates`,
  `skill_packs`) is frozen, not removed.
- **The news/content vertical is gone — migration `0206_drop_news_tables`
  DROPS its tables.** The optional news vertical (news crawler, shorts and
  storyboards, trend feed, newsletter, video performance) was retired; its
  models only stayed in core to keep the Alembic chain identical. Dropped:
  `news_sources`, `news_articles`, `news_post_schedules`, `newsletter_issues`,
  `storyboards`, `trend_signals`, `viral_shorts_settings`,
  `video_performance`, plus a raw `news_config` table if present, and the
  column `content_pipelines.rss_source_id` (its FK pointed into
  `news_sources`; `content_pipelines` itself stays — bench drafts and X-post
  approvals use it). **If your installation still holds data in these
  tables, dump them before upgrading** (`pg_dump -t <table>`); the downgrade
  recreates the schema empty. Also removed: the `/content` and `/news` nav
  entries (their pages were never part of this repository — dead links),
  the `storyboard-images` Files root, `NEWSLETTER_BRAND` / `NEWS_REPO_PATH`
  settings and compose passthroughs (safe to delete from `.env`; unknown
  keys are ignored), and `scripts/backfill_images.py`.

### Fixed
- **Fresh installs crash-looped: code from `main`, images from the last
  release.** The one-liner cloned `main` but pulled `ghcr.io/…:latest`, which
  only release tags publish — today's compose file on top of the last
  release's backend image (e.g. `mc-worker` running `python -m app.worker`,
  a module that image does not have). `install.sh` now clones the **latest
  release tag** (GitHub API, falling back to the repository's `vX.Y.Z` tags
  when rate-limited) and pins `MC_IMAGE_TAG` / `MC_AGENT_IMAGE_TAG` in `.env`
  to the same version. `--update` follows the same rule, refuses downgrades
  (lower release, or a release older than the database schema) and carries
  the fleet file across tag switches. `--channel edge` (alias `main`) keeps
  the old developer path: `main`, built locally, `MC_IMAGE_TAG=edge`.
  `--version vX.Y.Z` pins a specific release.
- **`install.sh` reports every missing prerequisite at once** (git, curl,
  openssl, docker, compose v2, daemon/permission) with the exact install
  command for Debian/Ubuntu/Raspberry Pi OS, Fedora or macOS — nothing is
  installed automatically. It also warns when Docker has no memory-limit
  support (Raspberry Pi OS default; see `docs/setup/raspberry-pi.md`).
- **Release images: verify first, tag second** (ADR-092). `release.yml` runs
  only for strict `vX.Y.Z` / `vX.Y.Z-pre` tags, pushes every image as
  `sha-<commit>`, verifies both architectures and the worker module, and only
  then re-tags the verified manifests to `X.Y.Z` (+ `X.Y`, `latest` for
  stable tags). A broken image never lands under `latest`. Release steps:
  `docs/setup/releasing.md` — publish the GitHub release after the workflow
  is green; the installer also skips a release whose images are missing.
- **`install.sh` keeps the `.env` inode** (writes in place instead of
  `mv`/`sed -i` — running containers bind-mount the file), runs `setup.sh` on
  `--update` so new keys are backfilled, and refuses to start a second
  Mission Control stack or to recreate one that runs from another directory.

## [0.2.0] - 2026-08-06

**Release highlights:** problem-first README + 18-page user handbook ·
prebuilt agent images on GHCR (first agent without a local build) ·
`make bridge-install` (cli-bridge as a managed service) · `setup.ps1`
WSL2 bootstrapper for Windows (verified end-to-end on real hardware) ·
demo crew in the seed · agent archive/restore fixed · fresh screenshots ·
compose no longer inherits the maintainer's host layout.

### Added
- **Agent images can come from GHCR** — the compose renderer derives agent
  image names from `MC_AGENT_IMAGE_PREFIX`/`MC_AGENT_IMAGE_TAG`. The default
  stays `""` (bare local names) until the v0.2.0 release publishes
  `mc-claude-agent` + `mc-agent-base`; the release flips the default.
  **Upgrade note for existing installs:** once the prefix becomes active,
  run `./scripts/build-agent-images.sh all` once — it now dual-tags local
  builds so they shadow the registry pull. omp/kimi images remain local-only
  (arm64-pinned binaries).

- **Solo-capability-aware sparkrun recipe switching (ADR-059):** the
  `/runtimes` recipe switcher now knows which sparkrun recipes actually fit
  the host's GPU count. Recipes needing more physical nodes than the host
  provides are rejected before anything is stopped; recipes needing more
  GPUs but only one node get a best-effort `--tensor-parallel` downscale.
  The recipe dropdown shows each entry's `tp`/`nodes` and visually disables
  non-solo-capable ones. A second post-launch check now verifies an actual
  `vllm serve` process came up (not just that the container exists), so a
  crashed/OOM'd launch is reported as a failure instead of a silent
  "unreachable" runtime.
- **Runtime autostart toggle (Engine Control v0, ADR-057):** runtimes with
  `autostart_supported=true` show an "Autostart bei Boot" toggle on
  `/runtimes` that flips a flag file on the bound host over SSH (a
  systemd unit checks it at boot to decide whether to start the inference
  engine). Three states — on / off / host unreachable — never optimistic;
  the toggle only flips after the backend reads the file back to confirm.
- **One-click agent creation:** "New Agent" now provisions cli-bridge
  agents automatically (host-helper render → config sync → container
  start) and can bind the LLM runtime directly in the create dialog.
  If the cli-bridge helper isn't running, the UI says so with the exact
  start command — and the agent detail page shows the latest
  provisioning failure inline instead of burying it in the activity feed.
- `GET /api/v1/cli-bridge/health` — host-helper reachability for the UI.
- **Automatic daily backups** — `make backup-schedule` installs a 03:00
  run of `backup.sh` (launchd on macOS, cron on Linux); `make backup`
  runs one now. The installer recommends it after first boot.

### Changed

- **BREAKING (security): Caddy now binds to `127.0.0.1` by default** instead
  of all interfaces. Nothing is reachable from the LAN until you opt in —
  previously anyone on a shared network could reach the app and, before the
  first admin registered, even claim the admin account. If you access MC
  from other devices (e.g. phone via Tailscale), set `MC_BIND_ADDRESS=0.0.0.0`
  in `.env` and run `docker compose up -d caddy`.
- **Boot guard (security):** in production the backend now refuses to start
  with a placeholder `JWT_SECRET_KEY` (forgeable admin tokens) or an empty
  `SECRETS_ENCRYPTION_KEY`, with a clear "run ./setup.sh" message — a bare
  `docker compose up` without setup.sh used to boot silently insecure.
- Container logs are capped (10 MB × 3 files per service) — they previously
  grew unbounded until the disk filled.

### Fixed

- **`backup.sh restore` now actually restores:** it recreates the database
  (drop + create — importing into a non-empty DB errored on every table)
  and also restores the matching `mc_data_*.tar.gz` (`~/.mc`: vault key
  material, agent configs, deliverables), which was silently skipped before.
- Version consistency: the frontend claimed `2.0.0` while the product is
  `0.1.1`; CasaOS manifest now digest-pins images like Umbrel/Runtipi;
  two-component release tags (e.g. `v0.5`) are now recognized by the
  update banner.
- `AgentCreate.agent_runtime` defaulted to the retired `openclaw` runtime
  — API callers omitting the field hit a CHECK-constraint 500.

## [0.1.1] — 2026-07-03

### Added

- **App-store packages** (`deploy/catalogs/`) — prepared submissions for
  Umbrel (digest-pinned multi-arch images, `exports.sh` secret derivation)
  and Runtipi (custom-store layout), plus a Portainer template and a fixed
  CasaOS manifest. All bundle a small Caddy proxy: the prebuilt frontend
  makes same-origin API calls, so `/api/*` must be routed alongside it.
- **Makefile** — self-documenting entry points (`make help`): setup, up,
  test, build, seed, update.
- **Dev/release Docker targets** — `make build-dev` builds backend/frontend
  images with hot reload and test extras; untargeted builds stay production.
- **Vertical tutorial** — `docs/setup/build-a-vertical.md`
  (community contribution, #9).
- README: full feature list, supported-runtimes matrix, live sessions
  screenshot.

### Changed

- `SECRETS_ENCRYPTION_KEY` may now be any passphrase — the backend derives
  a proper Fernet key from non-Fernet values (app-store installs can only
  supply random strings). Existing valid keys are used unchanged.

### Fixed

- Watchdog: review-stuck escalation no longer fires for tasks on archived
  boards.
- CI: all actions SHA-pinned (org policy); leak gate runs the license-free
  gitleaks CLI, digest-pinned.

## [0.1.0] — 2026-07-02

Initial public release. 🎉

### Highlights

- **Multi-runtime agent fleet** — CLI agents in Docker (Claude Code or any
  OpenAI-compatible runtime via the omp bridge) plus optional host-side
  agents, all dispatched through a poll-based lifecycle with ACK handshake,
  review gates and a safety watchdog (silent-abort auto-block, ADR-046).
- **Boards & pipeline view** — tasks flow inbox → in_progress → review →
  done across swim lanes; phase-based orchestration with a board lead that
  plans, delegates and reviews.
- **Runtime switching** — move an agent between LLM runtimes (Anthropic ↔
  local vLLM/LM Studio/Ollama) with one PATCH; containers are recreated
  atomically with rollback (ADR-027/028).
- **Agent git workflow** — repo per project, branch per task, PR on review,
  squash-merge on approve.
- **Knowledge base & memory** — board memory, agent lessons, global
  knowledge with timeline view; optional Obsidian vault export.
- **Secrets vault** — encrypted provider keys (Fernet), agent tokens hashed
  with PBKDF2, scope-based agent permissions (16 scopes).
- **Security posture** — backend reaches Docker only through a filtering
  socket-proxy (ADR-047); lean-core default boot with `voice`/`browser`
  compose profiles; honest threat model in SECURITY.md.
- **One-line install** — `curl -fsSL .../install.sh | bash` checks
  prerequisites, pulls the prebuilt GHCR images (multi-arch, local build
  as fallback), boots, migrates and opens the browser; `install.sh
  --update` updates an existing install. CI runs the installer end-to-end
  on every push (empty DB → full migration chain → first API call).
- **First-run wizard** — registering the first admin lands in a guided
  setup: connect an LLM provider key (encrypted vault), seed a demo
  board, provision the first agent.
- **Update story** — the UI hints when a newer release exists (daily
  check, silent offline); pin versions via `MC_IMAGE_TAG`.
- **Windows (experimental)** — WSL2 path or native PowerShell
  (`setup.ps1`); see `docs/setup/windows.md`.

### Notes

- Licensed under **AGPL-3.0**: free to use, self-host and modify; modified
  versions offered as a service must be published under the same license.

- Parts of the UI and code comments are German (the project's working
  language) — see the language note in the README.
- The private development history is not part of this repository; releases
  are published as sanitized snapshots (see `docs/decisions/043`).
