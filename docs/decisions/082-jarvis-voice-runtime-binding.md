# ADR-082 — Jarvis' voice model becomes a runtime binding instead of an env variable

**Status:** Accepted
**Date:** 2026-09-10
**Scope:** Backend/Runtime · Backend/API · Infra/Runtime (voice-worker) · Backend/Config

_Translated from German 2026-12; content unchanged._

## Context

Jarvis was the only agent whose voice provider/model did NOT go through the
runtime registry (ADR-027/028/048): `voice_worker/main.py::_build_realtime_model()`
read `VOICE_PROVIDER`/`VOICE_MODEL` directly from the container env
(`docker-compose.yml`, set via `.env`). A model change
(`gpt-realtime-2.1` → `gpt-live-1`) meant editing `.env` + `docker
compose up -d voice-worker` — every other agent switches its model in the
MC runtime picker without a deploy.

This is exactly the problem ADR-064 (HostHarnessAdapter registry) already solved for
host-launchd agents (Hermes, Grok, Kimi, Boss): a registry decides centrally which host harnesses
may carry a runtime binding and how a switch takes effect in place, without touching the generic
cli-bridge container machinery (compose rewrite, restart).
Jarvis is not a CLI harness — it runs as its own docker-compose service
(profile `voice`, LiveKit room join, realtime speech socket, no tmux, no
`agent.env`) — but it fits structurally into the same registry: "may MC switch this
agent, and how does the switch take effect" is exactly the same question.

An earlier attempt (PR #339, ADR-074, August 2026) had the same goal and
the same core design, but was never merged and has since fallen 194 commits
behind `main` (slot runtimes ADR-078, `supports_vision`,
`serving_since`, several router refactors). This ADR replaces ADR-074 with
the same design, ported to the current state.

## Decision

**Jarvis gets a real runtime binding** (`agents.runtime_id`), exactly
like every other agent. Two seed anchor rows (already in the live DB:
`voice-openai` / `voice_openai` / `gpt-realtime-2.1`, `voice-xai` /
`voice_xai` / `grok-voice-think-fast-1.0`) say WHICH provider — never a
key.

1. **New wire protocol `"voice"`** in `harness_compat.py`
   (`VOICE_RUNTIME_TYPES = {"voice_openai": "openai", "voice_xai": "xai"}`,
   classified in `runtime_protocol()` BEFORE the `_OPENAI_TYPES` check — otherwise
   `voice_openai` would slip through as `"openai"` and every
   OpenAI-speaking CLI harness (openclaude/omp/hermes) would appear
   compatible). `HARNESS_PROTOCOLS["jarvis"] = {"voice"}`.

2. **`JarvisVoiceAdapter`** in `HOST_ADAPTERS` (`host_harness_adapter.py`) —
   deliberately inert: `build_agent_env` returns `{}` (no `agent.env` exists
   for Jarvis), `bootstrap()` rejects with 422 (MC does not provision,
   docker-compose does), `reload()` is a no-op with a log line (a restart
   would cut off a running call — unnecessary, because the worker re-pulls on every
   call). `sync_host_agent_model()` aborts early for protocol `"voice"`
   (existing code path, no change needed) — so a switch never writes
   a file.

3. **`GET /api/v1/agent/voice/config`** (`agent_scoped.py`, harness
   `jarvis` only, otherwise 403) — returns `{provider, model, voice_id, runtime_slug,
   updated_at}`, never key material. `services/voice_runtime.py::
   resolve_voice_config()` resolves the binding, fail-soft: no/invalid
   binding → `{provider:"openai", model:null, ...}` + a warning in the log, never an
   error — the worker must never go silent.

4. **Mechanism of effect: pull per call.** `voice_worker/main.py::entrypoint()`
   calls `jarvis_core.mc_client.voice_config()` (3s timeout, fail-soft `None`)
   BEFORE building the realtime model. LiveKit gives a fresh room per call —
   so a change in the runtime picker takes effect from the next call
   on, without a container restart.

5. **Decision logic separated from the livekit import.** `jarvis_core/
   voice_provider.py::resolve_voice_choice()` carries the whole rule (MC
   beats env, env beats hardcoded default, a missing key on the
   chosen arm switches to the other one, no key on either arm
   raises) WITHOUT a single `livekit` import — this already went wrong
   once on 2026-08-21: ten worker tests lived in a module that
   needed `livekit`; when the package was missing from the backend venv they were silently
   skipped and reported as green. `voice_worker/main.py::
   _build_realtime_model()` remains the only place with a `livekit` import and
   is correspondingly thin (takes a finished `VoiceChoice`, only builds the
   plugin object).

6. **Model-change path for the operator:** the already existing
   `PATCH /api/v1/runtimes/db/{slug}` (generic, not restricted to probeable
   runtime types — it is already the only path for
   non-probeable cloud runtimes such as Anthropic) suffices unchanged: it
   emits `runtime.model_changed` + calls `mark_agents_for_sync()`, which for
   host agents with an adapter already calls `sync_host_agent_model()` +
   `adapter.reload()` and updates `agent.model` — **no new
   code needed**, the existing propagation path (ADR-054, extended by
   ADR-064/078) simply carries Jarvis along as soon as the adapter is registered.

7. **Voice per arm** (`VOICE_OPENAI_VOICE_ID`/`VOICE_XAI_VOICE_ID`, backend
   AND voice-worker env) — the voice names are disjoint between providers
   ("marin" for OpenAI, "ara" for xAI); a shared variable would break
   whichever arm is inactive.

8. **No migration needed.** `agents.harness = 'jarvis'` is already in
   the live DB (from an earlier, independent step) — the field exists
   and is set, only the compat matrix + the adapter were missing.

9. **Seed rows for fresh installs.** The two anchor rows previously lived
   only in this (the operator's) live DB, not in the `config/runtimes.json` seed that
   `runtime_seeder.py` reads on every first start (OSS self-host path,
   idempotent per slug). Without a seed row, a fresh self-host deploy would have
   left Jarvis with no bindable runtime at all. Both types are also added to
   `runtime_naming.CURATED_RUNTIME_TYPES` — otherwise the naming rule derives
   a chat-model-style name from `model_identifier` + the known provider host (`api.openai.com`/`api.x.ai`)
   and overwrites the curated
   "Jarvis Voice — …" title on first start.

10. **`api` field: Realtime vs. Live (follow-up, same day).** OpenAI's
    Live API (`v1/live/sessions`, WebSocket/WebRTC/SIP, voice model decoupled
    from the backend model via client/responses delegation) is a DIFFERENT
    wire protocol from the Realtime API that this worker's livekit plugin
    speaks — same provider, disjoint format (checked against OpenAI's docs,
    2026-09-10). `gpt-live-*` model names are the only signal
    for which of the two APIs a bound row means. The response therefore additionally
    carries `api: "realtime" | "live"`
    (`jarvis_core.voice_provider.classify_voice_api`, ONE rule, shared by backend
    and worker — the worker re-classifies the FINALLY chosen
    (provider, model) independently, because a key fallback can still switch the arm
    after MC's answer).

    **No Live transport in this PR** — only the detection + a clean
    rejection: `voice_worker/main.py::entrypoint()` checks `voice_choice.api`
    against `_API_TRANSPORTS` (today only `{"realtime": ...}`) BEFORE the model is
    built; if a builder is missing, the worker logs loudly, reports it via the
    new route `POST /api/v1/agent/voice/unsupported-model` (activity event
    `agent.voice_unsupported_model`, so the drift becomes visible in the feed
    instead of only being noticed at the next call) and falls back to the plain
    env defaults (Jarvis stays able to speak — never a silent
    failure with the wrong endpoint). `_build_realtime_model()` itself
    dispatches via the same `_API_TRANSPORTS` registry and now only raises
    defensively (last line of defence, not a normal path). A Live
    transport later is ONE builder + ONE registry entry, no
    restructuring.

## Alternatives

- **LiteLLM proxy as the interface (rejected for Hermes in ADR-064 as well):**
  would have introduced a third network hop per voice turn — unacceptable for realtime
  speech (low latency is critical). Rejected.
- **Runtime binding only as a display, switch still via env:** the
  picker UI would have lied (shows a value that a switch does not change) — exactly
  the ADR-056 finding 5 pattern (display ≠ effect). Rejected.
- **Polling instead of pull-per-call:** a background job that restarts the worker
  on a binding change would have cut off a running call and introduced one
  more moving part (watcher, Redis pub/sub) for a case
  that "re-read on the next call" already solves for free.
  Rejected.

## Consequences

### Positive
- Jarvis' voice model can be switched in the same picker as every other
  agent — no `.env` edit, no deploy for a model change.
- The existing propagation path (`mark_agents_for_sync`/`_sync_one`) carries
  Jarvis without new code — evidence that the adapter abstraction from
  ADR-064 holds as intended.
- The decision logic is testable without `livekit` (ordinary backend
  test run); the livekit-dependent tests run specifically against the real
  voice-worker image instead of silently skipping.

### Negative
- A second API call per call (backend round trip before session start) — with a
  3s timeout and fail-soft fallback a tolerable overhead compared to the
  previous immediate container start.
- The boundary must be stated in every explanation: the switch changes
  ONLY the voice channel. The text channel (`jarvis_core/brain.py`, Telegram) and
  `ask_frontier` stay fixed on their own configuration.
- A `gpt-live-*` bind does NOT run — the picker allows it (the runtime row
  is valid, `is_compatible()` only checks provider/harness, not the
  API sub-classification), but the worker refuses loudly instead of speaking,
  until a Live transport is added (open follow-up PR).

## References

- Affected files: `backend/app/services/harness_compat.py`,
  `backend/app/services/voice_runtime.py`,
  `backend/app/services/host_harness_adapter.py`,
  `backend/app/services/agent_runtime_switch.py`,
  `backend/app/services/runtime_naming.py` (`CURATED_RUNTIME_TYPES`),
  `backend/app/routers/agent_scoped.py`, `backend/config/runtimes.json`,
  `jarvis_core/voice_provider.py`, `jarvis_core/mc_client.py`,
  `voice_worker/main.py`, `docker-compose.yml`, `.env.example`
- Related ADRs: ADR-027, ADR-028, ADR-038 (rename voice agent → Jarvis),
  ADR-048, ADR-054 (runtime→agent model propagation), ADR-056 (finding 5,
  no keys in the response), ADR-060 (env-based provider switch — superseded by the
  runtime picker), ADR-061 (`jarvis_core` shared package),
  ADR-062 (Jarvis Intelligence/`ask_frontier`), ADR-064 (HostHarnessAdapter
  registry, pattern for this adapter), ADR-074 (earlier, never-merged
  draft of the same goal — replaced by this ADR)
