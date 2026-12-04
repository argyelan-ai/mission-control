# ADR-055 — GitHub connection as a configurable first-class integration (vault > env, live)

**Status:** Accepted
**Date:** 2026-07-05
**Scope:** Backend/Services | Backend/API | Frontend/Settings | Install

_Translated from German 2026-12; content unchanged._

## Context

The entire agent git workflow (repo per project, branch per task, PRs,
repos registry ADR-050/052) hung on two invisible `.env` variables:

- `GITHUB_OWNER` was **frozen at module import** in `git_service.py`
  — changes only took effect after a backend restart.
- `GH_TOKEN` was written by `_ensure_git_auth()` to `~/.git-credentials` exactly
  **once** — token rotation required a restart.
- No setup step asked for the values (install.sh, web wizard), no
  settings page showed the connection state, no endpoint could
  check it. Failure mode without config: generic `RuntimeError`s → HTTP 502.
- Contradiction with ADR-033, which assigns system tokens (explicitly incl. GitHub) to the
  secrets vault: the startup seed (`github_token` → vault) and the
  agent bootstrap delivery already existed, but `git_service` itself
  kept reading only `os.environ`.

For MC users of the public repo, the git integration was thus effectively
undiscoverable (Mark's point 5(e)).

## Decision

GitHub owner + token are resolved via **one central resolver**
(`services/github_config.py`) — **vault (`github_owner`,
`github_token`) before env (`GITHUB_OWNER`, `GH_TOKEN`)** — with a short
TTL cache (30s) and explicit invalidation on vault writes.
All consumers (git_service, repos/boards routers, task_context_builder,
visibility_monitor, template_renderer) go through the resolver; the
module constant `GITHUB_OWNER` and the one-time auth flag are removed.
`_ensure_git_auth()` rewrites the credentials on token change and
injects the resolved token as `GH_TOKEN`/`GITHUB_TOKEN` into every
`gh`/`git` subprocess env (vault value beats process env).

The integration becomes visible via:

- `GET /api/v1/repos/github-status[?probe=true]` — config view (sources,
  configured) + optional live check (`gh api user` / `users/{owner}` /
  `rate_limit`, 15s timeouts).
- `PUT /api/v1/repos/github-config` (admin) — owner/token into the vault
  (upsert; `""` deletes the vault value → env fallback), takes effect immediately.
- Settings → **GitHub** section (status card + test connection), optional
  **Connect GitHub step** in the setup wizard, onboarding banner on `/repos`,
  interactive owner/token prompt in `install.sh` (token silent, no echo).
- Startup seed extended: `GITHUB_OWNER` also moves idempotently into the
  vault; afterwards the resolver cache is primed (sync render contexts).

## Alternatives

- **Only `.env` + docs:** no restart-free setup, settings could not write anything
  (the backend cannot edit the host `.env`) → rejected.
- **Own `github_config` table (single row like `discord_config`):**
  clean, but a new migration + a third secrets store; the vault already fulfills
  ADR-033 and encrypts the token → rejected.
- **Env priority over vault:** vault edits from the UI would remain without effect
  as long as `.env` is set — exactly the invisible behavior that is to go away.
  Env deliberately remains the fallback for CLI-first setups → rejected.
- **Owner in per-user settings (`UserSettings`):** the owner is system-wide,
  not per-user → rejected.

## Consequences

### Positive
- Onboarding closed: install.sh → wizard → settings → /repos show
  the same state; "Test connection" proves the connection live.
- Token rotation + owner change without a backend restart; the
  visibility monitor wakes up as soon as an owner is configured
  (loop instead of startup abort).
- ADR-033 finally consistent: one store (vault), env only a fallback.

### Negative
- Two sources ⇒ diagnosis needs the source display (`owner_source`/
  `token_source` are therefore part of the status API and the UI).
- 30s TTL cache: direct DB manipulation of the vault (without the API) only takes effect
  after expiry; API paths invalidate explicitly.
- Tests must no longer patch `git_service.GITHUB_OWNER` — the seam is
  now env patch + `invalidate_github_config_cache()` (autouse fixture in
  conftest prevents cache leaks between tests).

## References

- Affected files: `backend/app/services/github_config.py` (new),
  `backend/app/services/git_service.py`, `backend/app/routers/repos.py`,
  `backend/app/routers/secrets.py`, `backend/app/main.py`,
  `backend/app/services/{task_context_builder,template_renderer,github_visibility_monitor}.py`,
  `install.sh`, `setup.sh`, `.env.example`,
  `frontend-v2/src/app/{settings,setup,repos}/`, `docs/setup/github.md`
- Related ADRs: ADR-033 (secrets vs credentials), ADR-050 (repos
  registry), ADR-052 (task repo selection)
