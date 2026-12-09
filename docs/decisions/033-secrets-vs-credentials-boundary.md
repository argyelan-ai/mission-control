# ADR-033 — Secrets vs Credentials: codify the boundary instead of unifying

**Status:** Accepted — amended by ADR-098 (2026-10-23): the credentials API is admin-only, the masked secret list operator+
**Date:** 2026-05-13 (accepted 2026-05-14)
**Scope:** Backend/DB · Backend/Auth · Agent Protocol · UX/Settings

_Translated from German 2026-12; content unchanged._

## Context

Mission Control today has two separate tables + routers for secret values. Both use the same Fernet encryption (`services/encryption.py`), but different schemas, auth models and consumers. Historically they emerged independently — `secrets` first for system tokens, `credentials` later for the UI vault — and the similarity of the names has led to recurring confusion.

### Today's reality

| Aspect | `secrets` | `credentials` |
|---|---|---|
| **Table** | `secrets` | `credentials` |
| **Identifier** | unique `key: str` (e.g. `openai_api_key`) | `id: UUID` + non-unique `name: str` |
| **Value shape** | single string (Fernet-encrypted) | JSON blob `{username, password}` / `{token}` / `{content}` |
| **Type system** | flat | typed: `login` \| `token` \| `custom` |
| **Write auth** | `Role.ADMIN` (POST/PATCH/DELETE) | `require_user` — any logged-in user (since ADR-098: `Role.ADMIN` for all routes) |
| **Agent-scoped endpoints** | none — agents can neither read nor write | `GET /api/v1/agent/boards/{board_id}/credentials[/{id}]` with scope `credentials:read` |
| **UI** | Settings → Secrets / API keys (admin-only) | Settings → Credentials tab (user-managed) |
| **Consumers** | `gateway_secrets_sync` (LLM provider keys → OpenClaw global), `secrets_helper` (per-agent `.env` provider key), `deploy.py`, `publish_adapters.py`, `newsletter_service.py`, `workflow_renderer.py`, `workflow_validator.py` | `agent_scoped.py` (visual-verify login, agent vault list/get), `linkedin_poster.py`, `task_context_builder.py` |
| **Typical entries** | 1 per provider/service: openai_api_key, anthropic_api_key, openclaw_token, discord_bot_token, github_token | N per use case: medewo-login, twitter-bearer, livekit-api-key, xai-api-key, custom-notes |

### Incident 2026-05-13 (Voice Foundation)

The operator creates 3 Voice Foundation secrets in the UI (`xai_api_key`, `livekit_api_key`, `livekit_api_secret`) → they land in the `credentials` table (the UI tab is called "Credentials"). Boss gets this from the brief: "Secrets are under `/api/v1/secrets`" → POST fails with 401 (admin-only, agents have no user JWT). The operator and Henry mutually refer to "the secrets" without being clear **which** table is meant. Three escalations until the routing was clarified (Sparky scope creep → Boss auth check → operator manual trigger in the UI).

The real bug is not the existence of two stores — it is the **lack of a clear boundary** and corresponding docs in SOUL.md/TOOLS.md.

### What follows from the code

The two stores actually address different problems:

- **`secrets`** is the "infrastructure token wallet": one global key per external service. Backend services use it to talk to OpenAI/Anthropic/GitHub/OpenClaw on behalf of the operator. Agents never need it directly — they get the derived values via `.env` (Sparky) or OAuth bootstrap (claude fleet).
- **`credentials`** is the "task-time vault": typed (login/token/custom), multi-instance, any user may write, agents read scope-protected. Use: an agent automates some website / API on behalf of the operator and needs login data or an API token for it.

In other words: `secrets` = "how MC itself talks to the world". `credentials` = "what MC hands the agents to get a task done".

## Decision

**Both tables stay separate.** We codify their roles instead of unifying them:

- **`secrets`** = **system token wallet** (sole source of truth for infrastructure tokens).
  - Exactly 1 entry per provider/service (`openai_api_key`, `anthropic_api_key`, `github_token`, `discord_bot_token`, `openclaw_token`).
  - Writing/changing/deleting exclusively by the operator (Role.ADMIN).
  - Backend services access via `secrets_helper.get_secret_plaintext_by_id()` or `get_secret_by_key()`.
  - Agents have **no** API access (no agent-scoped endpoint, no tooling).
  - Auto-sync into the OpenClaw gateway (`gateway_secrets_sync`) remains admin-only.

- **`credentials`** = **agent task vault** (sole source of truth for task-time secrets).
  - N entries per use case, freely nameable.
  - Typed: `login` (with mandatory `url` field), `token`, `custom`.
  - Writing by any logged-in user (the operator via UI).
  - Agents read via `GET /api/v1/agent/boards/{board_id}/credentials[/{id}]` with scope `credentials:read`.
  - If an agent had to create a new credential: currently **no** agent-scoped POST — the operator creates it manually in the UI. If this workflow causes a bottleneck, a dedicated agent-scoped POST with an additional scope `credentials:write` will be examined as a follow-up ADR.

### Accompanying doc updates (in scope of this ADR, to be done in follow-up commits)

1. **SOUL.md.j2 / TOOLS.md.j2**: section "Secrets vs Credentials" with a clear decision table and both curl examples. Agents get explicitly: "You have access to credentials (task vault). Secrets are system tokens that you never need directly — the backend service fetches them for you".
2. **UI labels**: the settings sidebar visually separates "API Keys" (= secrets) from "Credentials Vault" (= credentials). Today's tab title "Credentials" stays; the "Secrets" tab gets the subtitle "System Tokens (Admin only)".
3. **Task brief templates** (in `dispatch.py` `_build_dispatch_message`): if a task needs a credential, always **with credential_id**, never with "key". The example curl references only the agent-scoped endpoint.
4. **CLAUDE.md**: short rule "Do you need a system token (LLM provider, GH, Discord)? → `secrets`. Do you need a login/token for a task-specific action (website, external API, trading account)? → `credentials`."

## Alternatives

- **Alternative A — Unify: one `secrets` table, merge both use cases into it.**
  Rejected because:
  - Different schemas: `secrets.key` is unique, `credentials.name` is not. An entry merge would be lossy.
  - Different auth models: admin-write for system tokens is a deliberate security boundary (no user can accidentally overwrite openai_api_key). A shared table would have to introduce per-entry auth — more complex than two tables.
  - The agent read scope `credentials:read` must not be extended to system tokens (Sparky must never get at `openclaw_token`, otherwise he can reconfigure the gateway).
  - Migration would be risky: 23 secrets entries + 11 credentials entries live, every consumer would have to be touched.

- **Alternative B — Abolish credentials, squeeze everything into `secrets`.**
  Rejected because: it breaks the typed credential_type (login/token/custom), removes the valuable separation of username/password as JSON, and the operator loses the UI comfort zone (in the Voice Foundation flow he clearly creates "Credentials" in the UI, not "API keys").

- **Alternative C — Abolish secrets, squeeze everything into `credentials`.**
  Rejected because: the consumer list on `secrets` is large (gateway_secrets_sync, deploy, publish_adapters, newsletter, workflow_*). Migration would be a multi-day project with risk for the content pipeline + gateway sync. Above all, though: a unique per-provider `key` (`openai_api_key`) is a practical invariant — a typo in an entry name should not lead to two "OpenAI keys".

- **Alternative D — `secrets` as a view over `credentials`.**
  Rejected because: the auth boundary (admin vs user) could only be expressed on a view via a filter — shifts the problem into the app layer without real gain.

## Consequences

### Positive

- **Clear semantic boundary:** "Does it have a `key` (system-managed, once per service)? → `secrets`. Does it have a `name` + `credential_type` (task-managed, multi-instance)? → `credentials`."
- **Existing auth boundary stays:** Sparky can never get at `openclaw_token`, because the agent-scoped path leads via `credentials:read` and secrets simply do not exist there.
- **No migration needed:** all 23 `secrets` entries + 11 `credentials` entries stay where they are.
- **Agent briefs become unambiguous:** SOUL.md / TOOLS.md / dispatch.py templates reference the right endpoint from now on.

### Negative

- **Name similarity remains:** "secrets" and "credentials" still sound similar. Mitigation: sharpen UI labels ("API Keys" vs "Credentials Vault"), CLAUDE.md entry, clear docs in SOUL.md.
- **No central audit view:** whoever wants to create a new secret in the system must know which table. Mitigation: the settings UI shows both tabs in one place, with a subtitle.
- **If agents ever have to create credentials themselves:** we need a new agent-scoped POST with the `credentials:write` scope (follow-up ADR). Currently serious only for Boss in self-service onboarding flows.

### What does not happen

- No database migration.
- No API breaking changes — all existing endpoints keep path + auth.
- No change to the `secret_id` field on the `agents` table (the per-agent runtime provider key stays addressed via the secrets table).

## References

- Affected files:
  - `backend/app/models/secret.py` — `Secret` model
  - `backend/app/models/credential.py` — `Credential` model
  - `backend/app/routers/secrets.py` — admin-only CRUD + provider templates
  - `backend/app/routers/credentials.py` — user CRUD
  - `backend/app/routers/agent_scoped.py:3352-3421` — agent-scoped credentials GET
  - `backend/app/services/secrets_helper.py` — `get_secret_plaintext_by_id`
  - `backend/app/services/gateway_secrets_sync.py` — provider key sync to the OpenClaw gateway
  - `backend/templates/SOUL.md.j2`, `backend/templates/TOOLS.md.j2` — doc update (follow-up)
- Related ADRs:
  - [ADR-006](006-jinja2-template-source-of-truth.md) — templates as SoT, affects the SOUL.md / TOOLS.md doc updates
  - [ADR-009](009-agent-scoped-router-separat.md) — agent-scoped router separate
  - [ADR-027](027-universal-agent-runtime-binding.md) — `agent.secret_id` runtime binding
- Incident memory: `~/.claude/projects/-Users-<user>/memory/project_open_bugs_mc_agent_observability.md` (bug 8)
