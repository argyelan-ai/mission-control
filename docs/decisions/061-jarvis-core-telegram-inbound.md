# ADR-061 — jarvis_core (shared persona/tools/brain) + Telegram inbound

**Status:** Accepted · §2 (Telegram inbound) partially superseded by [ADR-085](085-head-per-job.md) (2026-09-22) — channels become output-only; inbound keeps running until re-routed · partially superseded by [ADR-102](102-cockpit-direction.md) (2026-11-17) — the voice agent as its own assistant goes; voice becomes a function in every chat (stage 2 decides the parts)
**Date:** 2026-07-10
**Scope:** Backend/Services · Backend/Config · Infra/Compose · voice_worker · Docs

_Translated from German 2026-12; content unchanged._

## Context

Jarvis (ADR-038) so far lived exclusively in the `voice_worker` container: the
persona (`JARVIS_INSTRUCTIONS`), 12 `@function_tool` methods and the
HTTP tool client (`voice_worker/mc_client.py`) were all tied tightly to LiveKit +
the realtime model. The operator could therefore only reach Jarvis at the
desk with a microphone.

Goal (wave V1): Jarvis **mobile via Telegram** — text and voice messages
in, text reply out. That requires the same persona and the same tools
over a second channel, without duplicating the logic. A text channel
also has no realtime model — it needs a classic chat-completions loop
with function calling.

## Decision

### 1. Shared package `jarvis_core/` (repo root)

Persona, tools, MC client and a text brain move into a channel-agnostic
package:

- **`persona.py`** — `PERSONA_CORE` (channel-agnostic: who Jarvis is, team roster,
  rules, tool triggers, concierge mode) + `VOICE_ADDENDUM` (pronunciation,
  spoken bridge words, voice drawer cards) + `TELEGRAM_ADDENDUM` (no
  display, links/paths in the text, graph only at the desk). `build_instructions(channel,
  briefing_ctx)` assembles core + addendum.
- **`channels.py`** — `Channel` capabilities (`supports_cards`,
  `supports_graph_highlight`); `VOICE` and `TELEGRAM`.
- **`tools.py`** — provider-neutral `ToolSpec`s (name, description, JSON schema,
  async handler, available channels). Handlers get `(client, channel, **kwargs)`
  and **degrade per channel**: `show_*` pushes a card at the desk, on Telegram
  it returns text/link; `highlight_graph` is voice-only (Telegram → polite
  refusal `desk_only`). `openai_tool_schemas(channel)` + `dispatch(...)`.
- **`mc_client.py`** — the former `voice_worker/mc_client.py`, moved
  here via `git mv` (history preserved). Base URL/token from env per process.
- **`brain.py`** — `JarvisBrain`: text mode. Takes user text + history, calls the
  OpenAI chat completions API with function calling, executes tool calls via
  `tools.dispatch`, returns final text + executed actions. Deliberately
  via `httpx` instead of the `openai` SDK — the backend already has `httpx`, no new
  heavyweight dependency + lock regeneration. `transcribe_audio()` uses the
  OpenAI transcription API (ogg/opus directly, no ffmpeg).

`voice_worker/main.py` becomes a **thin wrapper**: imports persona + tools +
mc_client from `jarvis_core`, the `@function_tool` methods delegate to the
shared handlers (`channel=VOICE`). Identical behaviour — all existing
voice tests stay green.

### 2. Telegram inbound in the backend

- `telegram_bot.py`: `allowed_updates` extended with `"message"`; polling is
  started **only** if the feature is gated on (otherwise unchanged: no
  getUpdates loop, only approval URL buttons). New `get_file_bytes()` helper
  (getFile → download) for voice notes.
- `services/jarvis_telegram.py` (`JarvisTelegramHandler`):
  - **Hard chat_id gate:** only messages from `settings.telegram_chat_id`
    are processed; everything else is logged and ignored (no reply to
    strangers).
  - Text → straight to `JarvisBrain`. Voice (`message.voice`, ogg/opus) → download →
    transcribe → brain; the transcript is prepended to the reply (`🎤 Verstanden:
    …`; German runtime string, "understood"), so that the operator sees STT errors immediately.
  - Conversation history per chat in Redis (last 20 messages, TTL 24h).
  - Tool calls run via the shared `mc_client` against the agent-scoped
    API path with the Jarvis token — **no auth bypass, no direct DB**.

**Feature gate:** everything is active only if `JARVIS_TELEGRAM_ENABLED=true` AND
`OPENAI_API_KEY` AND `JARVIS_AGENT_TOKEN` are set. Otherwise behaviour exactly as
today.

### 3. Build context / deploy

- **voice_worker:** build context raised to the repo root
  (`context: .`, `dockerfile: voice_worker/Dockerfile`), so that the
  Dockerfile can copy `jarvis_core/` into the image. The service is only built
  locally (not in the GHCR release matrix), so raising it is risk-free.
- **backend:** build context stays `./backend` (also the GHCR image path).
  `jarvis_core` lives in the repo root, outside this context — it is therefore provided as a
  **live mount** (`./jarvis_core:/app/jarvis_core:ro`), exactly as
  `./backend/templates` and `./docker` are already live-mounted today. The
  backend import of `jarvis_core` is **lazy + feature-gated**: if the mount is missing
  (pure GHCR image without a repo checkout), the inbound feature stays silently off.

## Alternatives

- **Bake jarvis_core into the backend image (keep context ./backend, package
  under `backend/jarvis_core`)** → Rejected in favour of the repo-root location, which keeps the
  symmetry "one shared package, both channels import `jarvis_core`"
  and follows the existing live-mount pattern (templates/docker).
- **Raise the backend build context to the repo root (like voice_worker)** → Rejected.
  The backend image is built via the GHCR release matrix with `context: ./backend`;
  a context change would extend the `COPY . .` to the entire repo root (incl.
  `frontend-v2`, `.git`) and change the image semantics + CI — too
  risky for an optional feature.
- **`openai` SDK instead of httpx** → Rejected. New heavyweight dependency +
  `requirements.lock` regeneration for a single chat-completions loop that
  `httpx` (already present) serves just as well.
- **ffmpeg conversion of the voice notes** → Not needed. The
  OpenAI transcription API accepts ogg/opus directly; the backend image stays
  lean.

## Consequences

### Positive
- One source of truth for persona + tools across all channels; a new channel
  will in future be "wrapper + channel definition".
- Jarvis becomes mobile (Telegram text + voice) without touching the voice experience.
- No new auth path: Telegram tool calls use the same agent-scoped token
  as voice (scopes apply).
- Default-off + lazy import: existing behaviour (approval URL buttons) unchanged,
  pure GHCR images without the mount are unaffected.

### Negative
- The `jarvis_core` live mount is an implicit deploy contract for the
  backend feature — documented in `.env.example`/compose, but a pure image
  without a repo checkout cannot activate the feature.
- Two build contexts for one package (voice: baked, backend: mounted) — a
  deliberate asymmetry that keeps the GHCR backend CI intact.

## Non-goals (V1)

No TTS audio reply, no voice approvals, no MCP, no UI — follow in V2.
