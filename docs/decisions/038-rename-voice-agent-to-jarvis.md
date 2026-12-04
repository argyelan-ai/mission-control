# ADR-038 — Rename Voice Agent to Jarvis

**Status:** Accepted
**Date:** 2026-05-16
**Scope:** Backend/DB (agent row + activity audit), voice-worker persona,
env vars, test fixtures, docs

_Translated from German 2026-12; content unchanged._

## Context

The xAI-Grok-based concierge agent (host runtime, runs in the
`voice-worker` Docker service) was entered into the `agents` table on 2026-05-15 under the name "Voice".
"Voice" is at the same time the name
of the LiveKit infrastructure underneath it: `voice-worker` container,
`/voice/token` + `/voice/graph-highlight` HTTP routes, `voice:graph-
highlight` Redis channel, `VoiceProvider`/`VoiceWidget`/`VoiceOverlay`
frontend components, LiveKit rooms `voice-{user_id}-…`.

This double meaning has been annoying since day 1:

- Every grep for "Voice" returns a mix of persona, agent-row and
  infra hits; every code reviewer has to triage per hit whether it means the
  agent, the system persona prompt, or the LiveKit layer.
- The operator asks in the chat "who created the task?" and sees "Voice" —
  unclear whether that was the persona or a generic LiveKit service.
- The activity-event logs ("Agent Voice created task: …") visually overlap
  with backend logs of `/voice/*` endpoints.
- In today's Telegram incident (the trigger session of ADR-037), the
  researcher posted a Telegram message with a literal "TELEGRAM" prefix, because
  SOUL.md did not distinguish clearly enough between channel name and header convention
  — the same class of namespace collision as Voice vs voice.

The "right" solution would be to cleanly separate the persona from the transport.
"Jarvis" is the persona name of the operator (see their "Jarvis vision" in
`~/Workspace/CLAUDE.md`, goals section). The LiveKit infrastructure is
generic — voice in, voice out — and keeps the name.

## Decision

**Three clearly separated layers, one renamed:**

1. **DB agent + persona identity** → "Voice" becomes **"Jarvis"**
   - `agents.name = 'Jarvis'` (UUID `156b915b-2642-4924-a16a-3d91123f9b6c`
     unchanged, PBKDF2 hash in `agents.agent_token_hash` unchanged)
   - System prompt in `voice_worker/main.py:JARVIS_INSTRUCTIONS` (`"Du
     bist Jarvis — persoenlicher Concierge des Operators…"`; German runtime string, "You are Jarvis — the operator's personal concierge…")
   - Test fixtures + comments that name the agent
2. **LiveKit infrastructure** → stays **"voice"**
   - Service name `voice-worker` in docker-compose
   - HTTP routes `/api/v1/voice/token`, `/api/v1/voice/graph-highlight`
   - Redis channel `voice:graph-highlight`
   - LiveKit room naming `voice-{user_id}-{ts}-{rand}`
   - Frontend `VoiceProvider`, `VoiceWidget`, `VoiceOverlay`,
     `useVoiceHighlight`, `VoiceHighlightBridge`
3. **Env-var convention** → follows the persona, not the infra
   - `VOICE_AGENT_TOKEN` becomes **`JARVIS_AGENT_TOKEN`**
   - `voice_worker/mc_client.py` reads with a fallback:
     `os.environ.get("JARVIS_AGENT_TOKEN") or os.environ.get("VOICE_AGENT_TOKEN")`
     so that a `.env` that has not been updated does not cause a 401 loop
     (bootstrap protection for at least one release cycle)

Migration `0120_rename_voice_agent_to_jarvis.py` does, atomically:

```sql
UPDATE agents
SET name = 'Jarvis'
WHERE id = '156b915b-2642-4924-a16a-3d91123f9b6c'
  AND name = 'Voice';

UPDATE activity_events
SET title = replace(title, 'Voice', 'Jarvis')
WHERE agent_id = '156b915b-…' AND title LIKE '%Voice%';
```

Both UPDATEs are idempotent (`name='Voice'` / `LIKE '%Voice%'` guards)
and scoped to the ID, so that a future second "Voice" row is not
accidentally renamed along with it. The 5 historical `activity_events`
are rewritten at the explicit request of the operator — for a running
system without external audit consumers, operator clarity matters more here than
audit immutability.

## Alternatives

- **Rename both layers** (`voice-worker` → `jarvis-worker`,
  `/voice/*` → `/jarvis/*`, `VoiceProvider` → `JarvisProvider`) →
  Rejected, because the LiveKit/xAI-realtime/WebRTC layer is generic
  voice-in/voice-out. If a second LLM backend is added tomorrow
  (e.g. a Spanish-only realtime worker), "jarvis" as an infra name would
  exclude it. Keeping persona ↔ infra separate is the
  future-proof boundary.
- **Change only the DB name, leave everything else** → Rejected, because the
  system prompt would then still say "You are Voice" — the persona
  would have to introduce itself verbally to the operator as "Voice" while the
  UI shows "Jarvis". Bad UX, every voice call would be a small
  dissonance.
- **Leave the env-var name unchanged** (`VOICE_AGENT_TOKEN`) → Discussed.
  Smaller touch-point footprint, but confusing in the long run because the
  token in the DB is bound to `Jarvis`. The operator decided on a rename
  + bootstrap fallback (quoting them: `"achte drauf das nichts kaputtgeht"`; German, "make sure nothing breaks"). <!-- lang-de-ok -->
- **Correct migration 0114 historically** (`name IN ('Boss', 'Jarvis')`
  instead of `('Boss', 'Voice')`) → Rejected. 0114 runs during migration
  replay before 0120, the agent is still called "Voice" at that point. An
  edit would silently break the replay behavior for restore scenarios.
  Instead: an ADR-038 hint comment in 0114 + 0120 does
  the rename atomically afterwards.
- **Do not rewrite the activity events** → Rejected because the operator explicitly
  demanded the rewrite. Argument: the 5 events have no external
  consumers (no BI export, no compliance audit), consistency in the
  UI takes precedence.

## Consequences

### Positive

- The persona ↔ infra boundary is now readable in the code: "Voice" = LiveKit,
  "Jarvis" = the persona running on it. Future greps are
  unambiguous.
- The operator talks to "Jarvis" in the UI, "Jarvis" introduces himself verbally as
  Jarvis, Telegram/Discord/notification events say "Jarvis".
- A future second voice persona (e.g. a second realtime worker for
  a different context) gets its own persona name without colliding with
  the infra.
- The env-var rename with fallback is defensive: a `.env` that has not been updated
  does not lead to a 401 loop, but silently reads the old var name.
- Idempotent migration guarded on ID + name: a second run is a no-op,
  foreign "Voice" rows (should they exist) stay untouched.
- Test suite (47 tests in 4 affected files) green after the update, including
  a necessary `assert payload["requested_by"] == "jarvis"`
  adjustment (previously "voice", now follows the slugified DB name).

### Negative

- **Historical audit records overwritten.** The 5 `activity_events`
  from the time of creation now say "Jarvis" although the agent was then
  called "Voice". Anyone doing a forensic DB-restore comparison analysis
  will see the drift. Accepted because no external audit consumers
  exist.
- **The VOICE_AGENT_TOKEN fallback is technical debt.** The `or
  os.environ.get("VOICE_AGENT_TOKEN")` fallback in `mc_client.py` has to be
  removed at some point. Until then someone could
  forget to migrate the `.env` and the container still runs — which defeats the
  bootstrap protection (silent drift between .env and
  compose). Should be cleaned up in 1-2 release cycles.
- **Migration 0114 carries an explanatory comment but no
  functional fix.** Anyone reading 0114 in isolation sees `name IN ('Boss',
  'Voice')` and has to read the ADR-038 hint comment to understand
  why there is no 'Jarvis' in it. Documentation debt.
- **Frontend components are still called `VoiceWidget` / `VoiceOverlay`**.
  A new frontend developer sees "VoiceWidget" and may think the agent
  is called "Voice" — documentation in ARCHITECTURE.md clarifies this, but
  there is no hint per component file.
- **The voice-worker container name `voice-worker` and the voice_worker/
  directory still suggest a "Voice" persona.** A consistent
  boundary is intentional (infra = voice), but that is not
  self-explanatory without the ADR.

## References

- Migration: `backend/alembic/versions/0120_rename_voice_agent_to_jarvis.py`
- Code:
  - `voice_worker/main.py` (JARVIS_INSTRUCTIONS persona, entrypoint logs)
  - `voice_worker/mc_client.py` (JARVIS_AGENT_TOKEN + fallback,
    JARVIS_BOARD_ID, all comment refs)
- Env: `.env` (`$HOME/.mc/secrets/mission-control/.env`),
  `docker-compose.yml` (voice-worker service env passthrough)
- Tests (all green after the rename):
  - `backend/tests/test_voice_graph_highlight.py` (5 fixtures + 1
    `requested_by` assertion)
  - `backend/tests/test_voice_worker_mc_client.py` (1 fixture + 1 comment)
  - `backend/tests/test_deliver_to_telegram.py` (3 references)
  - `backend/tests/test_vault_briefing.py` (5 `_make_agent("Jarvis", …)`)
- Docs:
  - `docs/agent-state.md` (roster table)
  - `docs/ARCHITECTURE.md` (vault section + change history)
- Related ADRs: ADR-034 (Vault as Source of Truth — defines
  agent coverage), ADR-033 (Secrets vs Credentials Boundary — same
  class of namespace separation), ADR-037 (mc finish preflight —
  sibling lesson from the same session)
- Live verify: `docker compose exec voice-worker python -c "import mc_client; …"`
  → `me status: 200, agent name: Jarvis, agent id: 156b915b-…`
