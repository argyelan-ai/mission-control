# ADR-043 — Open-Source Release: Portability & Identity Contract

**Status:** Accepted
**Date:** 2026-07-02
**Scope:** Infra/Deploy | Backend/Config | Release process

_Translated from German 2026-12; content unchanged._

## Context

MC is to be open-sourced. The repo contained (a) a real secret in code
(`DB_PASSWORD` in `tools/generate-agent-map.py`, in the history since April),
(b) personal data in ~480 files (operator name, email, employer,
Tailscale/LAN topology, `/Users/…` paths, Telegram chat ID) and (c) four
hard deploy blockers for outsiders (BSD-only `sed` in setup.sh, Caddy TLS block
with gitignored certs, machine-specific bind mounts, stale README/env).
The git history (2400+ commits) can therefore not be published.

## Decision

1. **Fresh-history release:** What is published is a sanitized
   single-commit export via `scripts/release-public.sh` (strips internal
   files, zero-grep gate over personal identifiers, gitleaks gate with a
   `.gitleaks.toml` allowlist for verified false positives). The
   private repo stays the dev home and is NEVER made public.
2. **Identity contract via env:** Everything operator-specific comes from
   `.env`/settings instead of from code: `OPERATOR_NAME` (agent templates render
   `{{ operator_name }}`), `GITHUB_OWNER`, `TELEGRAM_CHAT_ID`,
   `NEWSLETTER_BRAND`, `NEWS_REPO_PATH`, `HOST_SSH_USER`,
   `MC_OWNED_REPO_PREFIXES`, `DGX_SSH_HOST/USER`, `LIVEKIT_NODE_IP`,
   `PUBLIC_HOST`, `MC_REPO_PATH`, `HOST_UID`.
3. **Path contract:** Host paths are derived from `HOME_HOST`
   (`settings.home_host`); the repo path from `MC_REPO_PATH` (setup.sh
   writes `$(pwd)`). Machine-specific mounts (SSH keys, free-code)
   live in `docker-compose.override.yml` (example:
   `docker-compose.override.example.yml`).
4. **TLS model:** The shipped `Caddyfile` serves only `:80`. TLS is
   opt-in via `caddy/Caddyfile.tls.example` → `caddy/Caddyfile.local`
   (gitignored) + override mount.
5. **DB auth:** `pg_hba.conf` requires `scram-sha-256` for
   network connections (before: `trust`).

## Alternatives

- **History rewrite (filter-repo):** Rejected — with ~480 affected
  files across 2400 commits it is error-prone; commit messages/diffs remain a
  reconstruction risk.
- **Second, hand-maintained public repo:** Rejected — guaranteed drift.
  The release-script export is reproducible and gated.
- **Leave the operator identity hardcoded:** Rejected — public repo with
  personal references; it also breaks third-party deployments.

## Consequences

### Positive
- A fresh clone boots with `./setup.sh && docker compose up --build -d`
  on macOS and Linux (sed portability container-tested).
- Personal references configurable centrally; agents keep addressing the operator
  by name (`OPERATOR_NAME`).
- The release is a deterministic, double-gated build step.

### Negative / upgrade notes (existing installations)
- **pg_hba scram:** If `.env` `DB_PASSWORD` ever differed from the real Postgres
  role (invisible under `trust`), the upgrade fails →
  first set `ALTER USER mc PASSWORD` to the `.env` value.
- **TLS/Voice:** Without a `Caddyfile.local` override the former
  HTTPS endpoint disappears; without `LIVEKIT_NODE_IP` LiveKit advertises only
  `127.0.0.1` (voice unreachable remotely). Both deliberately opt-in.
- **Empty defaults:** `GITHUB_OWNER`/`DGX_SSH_*` are empty until set —
  features that need them are off until then.
- The `USE_SUBAGENT_DISPATCH` kill switch stays wired (review finding:
  contrary to the CLAUDE.md note "obsolete", the flag is active in 7 call sites).
  Whether it is really retired is a separate cleanup PR.

## Follow-ups
- Consolidate HOME_HOST resolution into one accessor (`settings.home_host`
  instead of ~15 ad-hoc `os.environ.get` places) — part of the modularization.
- Pull release excludes/identifier patterns out of the script into manifest files
  (`release/` config), CI gate.
- Strip the news/shorts vertical as a module (ADR follows with the
  modularization).
