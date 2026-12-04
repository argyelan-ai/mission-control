# ADR-060 — Voice Provider Switch to OpenAI Realtime, Env-Based xAI Fallback

**Status:** Amended by ADR-082 (2026-09-10) — `VOICE_PROVIDER`/`VOICE_MODEL`
remain as a fail-soft fallback (see `jarvis_core/voice_provider.py`),
but are no longer the primary path: the MC runtime binding in the picker
beats the env when a provider is bound. The rest of this document
(provider structure, `turn_detection`, fail-fast on a missing key) applies
unchanged to the env-fallback path.
**Date:** 2026-07-10
**Scope:** Infra/Runtime (voice-worker), Backend/Config (env), Docs

_Translated from German 2026-12; content unchanged._

## Context

The `voice-worker` container (Jarvis persona, ADR-038) so far spoke
exclusively via xAI's Grok Realtime API (`livekit-plugins-xai`),
hard-wired in the code in `voice_worker/main.py::VoiceAssistant.__init__`.
According to a comment in the code, xAI's realtime API is "OpenAI-Realtime-compatible"
(same `turn_detection` dict structure) — which suggests that a
provider switch is technically cheap, should xAI ever go down or
OpenAI's model (`gpt-realtime-2.1`, GA since 2026-07-06) come out
ahead in quality.

A hard-wired single provider has two problems:
- No fallback on provider outage — the operator loses Jarvis
  completely until the next deploy.
- No A/B comparison possible without a code change + rebuild.

## Decision

The **`VOICE_PROVIDER` env var** (default: `openai`) controls which
realtime model `voice_worker/main.py::_build_realtime_model()` builds:

- `openai` (default) — `livekit.plugins.openai.realtime.RealtimeModel`,
  model `VOICE_MODEL` (default `gpt-realtime-2.1`), voice `marin`
  (overridable via `VOICE_VOICE_ID`). Needs `OPENAI_API_KEY`.
- `xai` (fallback) — previous behavior unchanged:
  `livekit.plugins.xai.realtime.RealtimeModel`, voice `ara`
  (overridable via `VOICE_VOICE_ID`). Needs `XAI_API_KEY`.

`turn_detection` stays identical across providers (`_TURN_DETECTION`
module constant) — both plugins accept the same
`server_vad` dict structure.

Fail-fast: if the API key of the chosen provider is missing,
`_build_realtime_model()` immediately raises a `RuntimeError` with clear
instructions (which env var to set, or how to switch to the other
provider) — instead of failing cryptically only at the first LiveKit session connect.

`requirements.txt` now installs both extras
(`livekit-agents[openai,xai]~=1.5`), so that the fallback works without a rebuild
via an env-var change + container restart.

## Alternatives

- **OpenAI only, remove xAI entirely** → Rejected. No fallback on
  OpenAI outage, and the xAI integration (Grok Realtime) had already been
  proven in production — throwing it away without need is an unnecessary risk for a
  pure provider-preference decision.
- **Provider switchable at runtime via API (DB field instead of env)** →
  Rejected for v0. The voice-worker is a singleton container without
  existing config-sync infrastructure like cli-bridge agents (no
  `agent_runtime_switch` equivalent). Env var + restart is the
  existing pattern for this service (`VOICE_VOICE_ID` etc.) — a DB field
  would be over-engineering for a service without multi-instance need.
- **`model=` hard-set to `"gpt-realtime"` (plugin default) instead of
  configurable** → Rejected. The `VOICE_MODEL` env var allows switching to
  newer realtime models without a code change, analogous to `VOICE_VOICE_ID`.

## Consequences

### Positive
- A provider switch is an env-var flip + container restart, no
  code deploy.
- xAI stays as a tested fallback — no total outage on an
  OpenAI disruption, provided both keys are maintained in `.env`.
- The fail-fast error message saves debugging time on first setup
  (previously: a cryptic error deep in the LiveKit connect stack).
- `_build_realtime_model()` is unit-testable in isolation (plugin constructors
  mocked) — no real API calls needed for coverage of the
  provider/voice/fail-fast logic.

### Negative
- Two API keys to maintain in `.env` instead of one, if the operator
  wants real fallback operation (otherwise the default provider key is enough).
- Docker image gets somewhat larger (`livekit-agents[openai,xai]` instead of
  only `[xai]`).
- `VOICE_VOICE_ID` now has provider-dependent defaults (`marin` vs.
  `ara`) instead of a single global default — documentation duty in
  `.env.example`, otherwise confusing when switching providers.

## References

- Code: `voice_worker/main.py::_build_realtime_model()`,
  `voice_worker/main.py::_TURN_DETECTION`
- Tests: `backend/tests/test_voice_worker_realtime_provider.py`
- Env: `.env.example` (voice-agent section), `docker-compose.yml`
  (voice-worker service: `OPENAI_API_KEY`, `VOICE_PROVIDER`, `VOICE_MODEL`)
- Related ADRs: ADR-038 (Rename Voice Agent → Jarvis, persona/infra boundary)
