# Security Audit — Mission Control

## Important note on coverage

Phases A-D below were a sweep for dangerous **primitives**
(`shell=True`, `eval`, `verify=False`, CORS wildcard, hardcoded secrets).
The sweep was carried out cleanly and its results hold — but the
architectural question was never asked: **"which endpoints have no auth
dependency at all, and is that intentional in each case?"** That is exactly where the HIGH
finding below (`internal.py`) sat. No grep for forbidden function names
finds an endpoint whose problem is the *absence* of something. The
"no findings"/"otherwise clean" statements in phases A and C further down
apply only to what was actually checked (see there) — not as a
comprehensive auth-coverage statement for the whole repo. This section
was added after the PR #404 review (state `d95eaa08`), which uncovered exactly this
gap.

| Severity | File:line | Problem | Fix |
|---|---|---|---|
| High | backend/app/routers/internal.py:173-235 | `GET /api/v1/internal/bootstrap` was unauthenticated and, given a known agent name, returned all vault secrets in plaintext (MC_AGENT_TOKEN, GH_TOKEN with repo scope, provider keys, ELEVENLABS/HIGGSFIELD/X tokens). The docstring claimed a Caddy network restriction that did not exist. | Bearer header check (`INTERNAL_BOOTSTRAP_SECRET`, `secrets.compare_digest`) + Caddy `respond 403` on `/api/v1/internal/*` BEFORE the generic `/api/*` handler. In production the boot fails hard without a configured secret (`validate_boot_secrets`). |
| Medium | backend/app/main.py:847-854 | The `slowapi` `Limiter(default_limits=["120/minute"])` was built, but without `SlowAPIMiddleware` or `@limiter.limit` decorators it had no effect — de facto **no** global rate limiting, although the code looked like it. | `app.add_middleware(PathExemptSlowAPIMiddleware)` (slowapi plus path exemptions, `app/rate_limit.py`); budget raised to `600/minute`, because the operator's browser is ONE IP for the whole UI. Not counted: `/api/v1/agent/*`, `/api/v1/internal/*`, `/health` and SSE streams — the fleet polls every second and would otherwise have been able to lock the operator out of their own UI. Disabled in tests (a shared fake client IP would otherwise have triggered spurious 429s across the whole suite). Tests assert a real HTTP 429 and the exemptions. |
| Medium/Low | backend/app/routers/auth.py:176 | The login rate limiter keyed on `request.client.host`, which behind Caddy was the Caddy container IP for every request (Uvicorn ran without `--proxy-headers`). Consequence: all users shared one bucket — 5 wrong passwords from anyone locked the login for everyone for 15 minutes; it did not limit per attacker at all. | Uvicorn started with `--proxy-headers`. The trust list comes from `backend/docker-entrypoint.sh` (`FORWARDED_ALLOW_IPS`): the own container subnets WITHOUT the bridge gateways, computed at startup from `/proc/net/route` (`backend/app/proxy_trust.py`). Caddy is believed, a host process via the published port `127.0.0.1:8000` is not. `request.client.host` then returns the real client IP; no code fix to the limiter keying itself was needed. **Correction to the first version of this PR:** it used `--forwarded-allow-ips=*` with the reasoning that `backend` publishes no host port — that was wrong (`docker-compose.yml` publishes `127.0.0.1:8000:8000`, the host agents need it), which would have let any local process forge `X-Forwarded-For`. |
| Medium | backend/app/services/host_onboarding.py, runtime_manager.py (`_ssh_run`), agent_bootstrap.py, routers/cli_terminal.py | Every SSH connection ran without host key verification (asyncssh `known_hosts=None`, system ssh `StrictHostKeyChecking=no` + `UserKnownHostsFile=/dev/null`). A different device at a box's address would have received MC's commands — and, with password onboarding, the password too. | Trust on first use (`services/ssh_host_keys.py`, migration 0216): first contact stores the host key on the host row (event `host.ssh_key_learned`), after that the box must present exactly this key; a different key is rejected before login (event `host.ssh_key_mismatch`, the rejected key stays stored). Re-trusting only via the admin endpoint `POST /api/v1/hosts/{id}/ssh-host-key/trust` with the fingerprint of exactly this key. System ssh (backend → MC host): `StrictHostKeyChecking=accept-new` against `~/.mc/ssh/known_hosts`. Connections without a `host_id` (settings fallback, legacy field `runtime.host`, callers using `to_registry_dict()` such as idle stop and readiness gate, memory preparation) are bound to the host row with the same address. The ed25519 key is preferably learned (asyncssh otherwise takes RSA); messages name the algorithm and key file. **Open gap:** only an address with no host row at all (ad-hoc probe in the box wizard before creation) remains unchecked (warning in the log). |
| Low | backend/app/auth.py:127 | `require_user` accepts a session token via the `?token=` query parameter — it ends up in proxy access logs, browser history, `Referer` headers. | Deliberately accepted risk, not removed (understandable for SSE connections without custom headers). Documented here instead of silently omitted. |
| Low | backend/scripts/setup_discord_channels.py:118 | The first 20 characters of the Discord bot token were logged to stdout (terminal scrollback/CI logs) | Print only the last 4 characters, masked |

## Phase A — Secrets & Config

Checked: hardcoded tokens/keys/passwords (regex heuristic across backend/frontend/docker), `.env` files in git (only the `.env.j2` template is tracked, correct), CORS `allow_origins` in `backend/app/main.py:823` (explicit origin list incl. configurable `PUBLIC_HOST`/`EXTRA_CORS_ORIGINS`, no wildcard `*`), `verify=False`/unverified SSL contexts (no hits), secrets in logging (see finding below), `debug=True`/Docker Compose with hardcoded secrets (no hits). No further findings for the primitives checked — but see the note above: whether an endpoint has an auth dependency at all was not part of this grep. The HIGH finding (`internal.py`) lay exactly in this gap.

## Phase B — Command Execution

Checked: `shell=True` calls (tools/generate-agent-map.py, scripts/cli-bridge.py) — bridge endpoints consistently quote user input via `shlex.quote()`, the map generator tool is a local maintainer script without external input. `cli_terminal.py` and `docker_agent_sync.py` use exclusively `create_subprocess_exec`/`subprocess.run` with argv lists (no shell string), container names are derived from DB slugs and restricted to the `mc-agent-*` prefix via `assert`. `os.system`/`eval`/`exec` — no hits in the backend. No findings, nothing fixed.

## Phase C — Auth & Input

Checked: f-string SQL (`agents.py:1180`, `vault_index.py:160/179`, `mc_henry_sunset.py:133`) — column/table names come either from schema introspection with a `_SQL_NAME_RE` whitelist or are static, values are consistently parameter-bound (`:dashed`, `:hex`). Path traversal in `vault.py` (`_safe_path`, `_safe_trash_filename`), `skills.py` (`get_skill_content`/`update_skill_content`), `clawhub.py` (zip-slip protection in `install_skill`) — each with explicit `..`/absolute-path rejection plus a `resolve()` + `relative_to()` double check. Auth (`backend/app/auth.py`): bcrypt for passwords, PBKDF2-HMAC + `hmac.compare_digest` for agent tokens, `secrets.compare_digest` for the local auth token, JWT with expiry (8h) and `token_version` invalidation. `config.py:validate_boot_secrets` refuses a production start with a placeholder JWT secret/empty encryption key. The credential vault (`encryption.py`) uses Fernet, refuses to start without a key. No findings for SQL injection, path traversal and the auth mechanisms checked — but here too the note above applies: what was checked is whether existing auth checks are implemented correctly, not whether every endpoint has one at all. Added later in a subsequent review (PR #404): rate limiting was de facto ineffective for login and globally (see the findings table above), and a session token via query parameter is an accepted low risk (see below).

## Phase D — Docker & Frontend

Checked: `docker-compose.yml` — all service ports bind to `127.0.0.1` except Caddy (`${MC_BIND_ADDRESS:-127.0.0.1}`), no `privileged: true` in any compose file, `docker.sock` is mounted only read-only into `docker-socket-proxy` (no direct backend access), the proxy explicitly whitelists only the required API paths (BUILD/SWARM/SYSTEM=0). Frontend: no `dangerouslySetInnerHTML`, no `localStorage`/`sessionStorage` (auth runs entirely via httpOnly cookie + bearer header, no client-side token storage), no secrets in `NEXT_PUBLIC_*` vars.

The last finding (SSE cookie Secure flag) is fixed with PR #416: the `mc_sse_token` cookie in `backend/app/routers/auth.py` sets `Secure` as soon as the request arrives over HTTPS. Details below under "Fixed in PR #416".

## Phase E — Auth Coverage (retroactive, PR #404 review)

The three vectors listed in the findings table above were specifically re-checked after phases A-D had not found them (see "Important note" above). In addition, the following concretely named vectors were verified and confirmed clean:

| Vector | Result |
|---|---|
| Deserialization | Clean — no `pickle`/`marshal`/`yaml.load` in the backend, and no `yaml.safe_load` either. |
| JWT & algorithms | Clean — `algorithms=[HS256]` pinned at all 12 decode sites, no `alg=none` window. Scope confusion between session and bench-view tokens is explicitly caught in `auth.py:147-152`. |
| SSRF | Clean — no user-controlled outbound URL in `routers/`/`services/`; httpx targets are constants or config values. |
| IDOR / ownership | Clean where spot-checked — `agent_scoped` consistently hangs on `require_scope(...)`, task access checks `assigned_agent_id`/`owner_agent_id`, deliverable paths with `..` rejection plus `realpath()` + prefix check. |
| Secrets in migrations/seeds | Clean — 193 Alembic revisions, no hardcoded credentials. |

## Fixed in PR #416 (SSE cookie Secure flag)

**Low — `mc_sse_token` cookie without `Secure` flag** (`backend/app/routers/auth.py`) — **FIXED in PR #416** (`security/sse-cookie-secure-flag`): `secure=request.url.scheme == "https"`, test `backend/tests/test_sse_cookie_secure_flag.py`

> State after the merge of #416: `secure=` is set when the request arrives over HTTPS (Tailscale HTTPS access); over plaintext HTTP on the LAN the cookie stays without `Secure`, otherwise the session would not work there.

The cookie is `httponly=True` and `samesite="lax"`, but carried no `secure` — it would also be transmitted over plaintext HTTP. Important for the risk assessment: `mc_sse_token` is **not a pure SSE cookie** — `require_user` falls back to this cookie for **every** route when no bearer token is present. It is a full session credential.

**Chosen criterion:** `secure=request.url.scheme == "https"` (ASGI `scope["scheme"]`). Behind Caddy, Uvicorn runs with `--proxy-headers` and a trust list that includes Caddy (backend/docker-entrypoint.sh, PR #404) — `ProxyHeadersMiddleware` derives the scheme from `X-Forwarded-Proto` of the trusted proxy, so the flag works correctly behind the reverse proxy. On plain HTTP (localhost, LAN via `MC_BIND_ADDRESS=0.0.0.0`, Tailscale without TLS) `Secure` is deliberately NOT set — a blanket `secure=True` would have been discarded by the browser on plaintext login and locked the user out of their own UI.

Both directions are proven by test in PR #416 (`backend/tests/test_sse_cookie_secure_flag.py` — the file exists only with this PR): HTTPS login sets `Secure`, plaintext HTTP login does not — and the session afterwards works via the cookie on a `require_user` route (`/api/v1/auth/me` → 200).

**Low — session token via query parameter** (`backend/app/auth.py:127`)

`require_user` accepts `?token=` as a fallback. Query strings end up in proxy access logs, browser history and `Referer` headers. Understandable for SSE connections without custom header support, hence not removed — but deliberately documented here as an accepted risk instead of remaining implicitly unmentioned.
