# Host-Side launchd Agents

These plists run on the operator's macOS host via `launchd` and
periodically start Mission Control's own monitor scripts. They are NOT
part of the Docker stack — they are host-native schedules for observability.

## Installation on a New Host

Once, after cloning the repo:

```bash
# 1. Copy the launchd plists to ~/Library/LaunchAgents/ (do not symlink —
#    launchd does not accept symlinks in this path). The wake helper
#    (com.mc.porsche-wake-watcher) is optional and has its own procedure,
#    see below — do not copy it blindly.
cp scripts/launchd/com.mc.memory-sampler.plist \
   scripts/launchd/com.mc.poll-health.plist \
   scripts/launchd/com.mc.docker-health-restart.plist ~/Library/LaunchAgents/

# 2. Bind the host path for helper scripts to the repo via symlink
mkdir -p ~/.mc
ln -sf "$(pwd)/scripts/memory-sampler.sh"         ~/.mc/memory-sampler.sh
ln -sf "$(pwd)/scripts/poll-health-check.sh"      ~/.mc/poll-health-check.sh
ln -sf "$(pwd)/scripts/docker-health-restart.sh"  ~/.mc/docker-health-restart.sh

# 3. Load the launchd agents
launchctl load ~/Library/LaunchAgents/com.mc.memory-sampler.plist
launchctl load ~/Library/LaunchAgents/com.mc.poll-health.plist
launchctl load ~/Library/LaunchAgents/com.mc.docker-health-restart.plist

# 4. (Only if the boss host is not installed yet) Boss runtime via a separate installer
scripts/install-boss-host.sh
```

Verify:

```bash
launchctl list | grep 'com.mc\.'
# Should show: com.mc.memory-sampler, com.mc.poll-health and com.mc.docker-health-restart
```

## What Each Agent Does

### `com.mc.memory-sampler`
- **Script:** `scripts/memory-sampler.sh`
- **Interval:** 30 min
- **Purpose:** Container RAM snapshot as CSV for memory-leak investigation
- **Output:** `~/.mc/memory-samples.csv`
- **Evaluating:** see the memory note `project_memory_sampler_check.md`

### `com.mc.poll-health`
- **Script:** `scripts/poll-health-check.sh`
- **Interval:** 5 min
- **Purpose:** Alert system for silent failures in the boss host `poll.sh` — when
  shell-escape errors, `mc command not found` or DB integrity errors
  show up in poll.log, a Telegram alert goes to the operator via the reports bot.
- **State:** `~/.mc/poll-health-state` (cooldown 1h per error pattern)
- **Log:** `~/.mc/poll-health.log`
- **Context:** created 2026-04-23 after the Bug C incident — 2 weeks of drift went unnoticed

### `com.mc.docker-health-restart`
- **Script:** `scripts/docker-health-restart.sh`
- **Interval:** 60s
- **Purpose:** Allowlist-based host watcher for unhealthy Docker
  services (`cdp-browser`, `playwright-mcp`). Debounced in both directions:
  a single unhealthy tick does not trigger an attempt yet (only 2 in a
  row do), and a single healthy tick does not clear a running incident
  yet (only 3 in a row count as over) — otherwise a flapping service
  starts over at attempt 1 after every brief recovery. On
  unhealthy: `docker restart` with exponential backoff (120s → 240s), max. 3
  attempts, then stop + exactly one Telegram message — which only counts as
  delivered once it demonstrably arrived (up to 5 retries on a
  Telegram outage, after which it goes quiet, logged, instead of pestering endlessly).
  **mc-agent-\* containers are never touched, enforced by a hard guard**, no matter what is in
  the allowlist.
- **State:** `~/.mc/docker-health-restart-state/<service>.state` (attempts,
  last attempt, notified flag, given-up flag, failed attempts of the
  give-up message, consecutive unhealthy/healthy ticks — per
  service, reset only after 3 consecutive healthy ticks)
- **Log:** `~/.mc/docker-health-restart.log`
- **Context:** created 2026-09-13, after the cdp-browser container reported
  `healthy` for 5 days while the WebSocket connection was stuck
  (PR #544 fixes the detection itself — CDP/WS healthcheck instead of HTTP only;
  this job closes the remaining gap: detecting alone does not heal,
  without this job the container would stay stuck until a human
  intervenes). Deliberately SEPARATE from `com.mc.poll-health` (different concern:
  Docker container health instead of boss-host log patterns; different interval:
  60s instead of 5 min). An autoheal sidecar with a `docker.sock` mount was
  rejected — full access to the Docker host for a stuck browser
  is disproportionate. The host-side route via launchd, on the other hand, needs
  no additional container privileges (the Docker rights are on the host
  anyway) and is therefore ordinary infrastructure work.
- **Rationale for the numbers:** 60s interval as specified. 3 attempts survive
  transient outliers without working endlessly on a truly broken service.
  A 120s base backoff (doubling) gives the candidates' healthcheck
  (up to ~90s settle time: interval 30s × retries 3) a fair
  chance before the next verdict. Exactly 2 possible messages per incident
  (start + give-up) instead of one per tick — the trigger was another incident with
  13 repeat messages in 2h. 2 consecutive unhealthy ticks before
  the first attempt filter out a single missed healthcheck.
  3 consecutive healthy ticks (> 120s base backoff) before the
  full reset prevent a flapping service from starting a complete new round
  after every brief recovery (reviewer review of PR #546,
  round 2 — without this debouncing, a service flapping every 3 ticks
  would produce ~30 messages/h instead of at most 2 per incident).
- **Known gap (deliberately not part of this card):** without this job
  nobody reacts automatically to `unhealthy` TODAY — `restart:
  unless-stopped` in docker-compose.yml only applies on process exit, not
  on a healthcheck failure. This job closes exactly that gap for
  the two listed services.

### `com.mc.porsche-wake-watcher` (optional — only with a power-managed box)
- **Script:** `scripts/porsche-wake-watcher.py` — runs from the **stable
  host checkout** `~/.mc/checkouts/mission-control` (pinned to `main` by
  `docker/shared/ensure-checkout.sh`, never used for development). **Never** point it at
  a git worktree (deleted after the PR) or at your own
  working checkout (arbitrary branch).
- **Python:** `/usr/bin/python3` — the Mac's own version (3.9.6). The script
  therefore stays standard-library-only and 3.9-compatible (no `X | None` in
  type annotations). Otherwise it crashes on load and never writes a
  sign of life. A test checks this (`test_watcher_source_is_python_39`).
- **Trigger:** `WatchPaths` on `~/.mc/wake-requests` + every 30 s.
- **Purpose:** The backend in Docker cannot send a magic packet. It drops
  `<slug>.request.json`, the watcher calls the wake script and clears the
  request away (`<slug>.done.json` + `<slug>.status.json`).
- **Sign of life:** Every run updates `~/.mc/wake-requests/watcher.alive`.
  If the file is older than ~90 s or missing, the backend answers a
  "wake" with 503 "Weck-Helfer läuft nicht" (wake helper is not running) instead of "Wird geweckt…" (being woken…). <!-- lang-de-ok -->
- **Old requests:** A request older than 5 min (`MC_WAKE_REQUEST_MAX_AGE_S`)
  is cleared away **without waking** (`status.json`: `expired`). A request left
  lying around therefore does not wake the box on first start.
- **Install** (replace `YOUR_USER` in the plist with the macOS user):

```bash
docker/shared/ensure-checkout.sh                       # stable checkout present + current
ls -la ~/.mc/wake-requests/                            # look at old *.request.json
sed "s#/Users/YOUR_USER#$HOME#g" scripts/launchd/com.mc.porsche-wake-watcher.plist \
  > ~/Library/LaunchAgents/com.mc.porsche-wake-watcher.plist
launchctl load ~/Library/LaunchAgents/com.mc.porsche-wake-watcher.plist
# Proof: sign of life younger than 30 s, old requests cleared as expired
stat -f '%Sm' ~/.mc/wake-requests/watcher.alive; cat ~/.mc/wake-requests/*.status.json
```

- **Log:** `~/.mc/logs/porsche-wake-watcher.out.log`

## Stop / Uninstall

```bash
launchctl unload ~/Library/LaunchAgents/com.mc.memory-sampler.plist
launchctl unload ~/Library/LaunchAgents/com.mc.poll-health.plist
launchctl unload ~/Library/LaunchAgents/com.mc.docker-health-restart.plist
rm ~/Library/LaunchAgents/com.mc.memory-sampler.plist
rm ~/Library/LaunchAgents/com.mc.poll-health.plist
rm ~/Library/LaunchAgents/com.mc.docker-health-restart.plist
# Wake helper (if installed); afterwards "wake" reports 503 as soon as the
# sign of life is older than ~90 s
launchctl unload ~/Library/LaunchAgents/com.mc.porsche-wake-watcher.plist
rm ~/Library/LaunchAgents/com.mc.porsche-wake-watcher.plist
```

The scripts themselves (`scripts/memory-sampler.sh`, `scripts/poll-health-check.sh`,
`scripts/docker-health-restart.sh`) stay in the repo and can be called
manually if needed.

## Docker Health Restart: Adding a Service to the Allowlist

`ALLOWLIST=(...)` at the top of `scripts/docker-health-restart.sh` is an
**allowlist** — only what is explicitly listed there is ever restarted
automatically. Before adding a service, check:

1. Is the service **stateless** (no data loss on restart)? If not
   (e.g. `db`, `redis`, `qdrant`) → do NOT add it, a blind restart risks
   data loss/corruption.
2. Does the service have its own `healthcheck:` in `docker-compose.yml`?
   Without a healthcheck, `docker inspect` returns `no-healthcheck` and the
   watcher does nothing (no false alarm, but no protection either).
3. Is it a `mc-agent-*` container? → The hard guard in the script ignores it
   anyway, regardless of the allowlist. Never try to
   bypass it — an agent with a running task must never be restarted
   automatically.
4. `backend`/`frontend`/`caddy`/`mc-worker` run through the existing
   deploy workflow with backup + record (see TOOLS.md "Deploy the Docker
   environment") — do not duplicate that here.

## launchd Refresh After Script Updates

When `scripts/memory-sampler.sh` or `scripts/poll-health-check.sh` are updated in the repo
via `git pull`, **no launchd reload is needed** — the
symlinks in `~/.mc/` point to the repo version, and launchd runs the current code at the next
interval.

Only when the plist file itself changes (e.g. `StartInterval` adjusted)
does the agent have to be reloaded:

```bash
cp scripts/launchd/com.mc.poll-health.plist ~/Library/LaunchAgents/
launchctl unload ~/Library/LaunchAgents/com.mc.poll-health.plist
launchctl load ~/Library/LaunchAgents/com.mc.poll-health.plist
```
