# ADR-083 — Jarvis GPT-Live transport (preliminary, LiveKit PR #7212)

**Status:** Accepted. `_API_TRANSPORTS["live"]` is implemented with this PR and
built into the consolidated `voice_worker/Dockerfile`. Since the merge with ADR-082
(#491, "Jarvis' voice model becomes a runtime binding"), a `VOICE_API` env var no
longer decides which transport Jarvis speaks; `classify_voice_api()` does, based on
the bound/configured model name (`gpt-live-*` → live) — see Polish 6. **Deploy step
MANDATORY:** Jarvis must be explicitly bound to the seed row `voice-openai-live`
(`gpt-live-1`) in the MC runtime picker — without this binding Jarvis stays on
Realtime, even with this PR merged (review finding, see Polish 7). Still
"preliminary", because LiveKit PR #7212 is still open (see cleanup below).

> **Status note 2026-09-13:** The "preliminary" state is done. LiveKit PR #7212 was
> merged on 2026-09-10 and released regularly on PyPI with `livekit-agents` /
> `livekit-plugins-openai` **1.8.1**. `voice_worker/requirements.txt` now simply pins
> `==1.8.1`; the `--force-reinstall --no-deps` block by PR SHA in
> `voice_worker/Dockerfile` is gone (the build-time import check on `GPTLiveModel`
> stays as regression protection). The rest of this ADR still describes the state of
> 2026-09-10 and is not rewritten.
>
> Still open (not solved by this cleanup, waiting for 1.8.2): two fixes that exist
> only in LiveKit's `main` — (a) the audio buffer is not flushed after a connection
> drop (distorted sound), (b) the abort codes do not know `account_deactivated` and
> `billing_hard_limit_reached`, so the worker reconnects endlessly at a hard credit
> limit instead of aborting clearly.

**Date:** 2026-09-10
**Scope:** Infra/Runtime (voice_worker) | Backend/Voice

_Translated from German 2026-12; content unchanged._

## Way back (if gpt-live-1 / the preliminary plugin causes problems)

1. **Reset the runtime binding (the actual switch since ADR-082):** bind Jarvis in the
   MC runtime picker back to `voice-openai` (`gpt-realtime-2.1`). Takes effect from the
   next call, no container restart needed (the binding is fetched fresh per call,
   `voice_worker/main.py::entrypoint()`).
2. If MC itself is unreachable (the binding cannot be read): in `.env` (the symlinked
   secrets `.env` of the mission-control deployment) set `VOICE_MODEL` to
   `gpt-realtime-2.1` (NOT `gpt-live-1`, otherwise the env fallback classifies
   `api="live"` again), `VOICE_PROVIDER=openai` (unchanged). Since Polish 6 there is no
   `VOICE_API` var to set/remove any more.
3. For an image rollback additionally: `entrypoint()`'s guard (Polish 7, review finding 2)
   catches exactly this case on its own — if an older image without the preliminary
   plugin block is running and the binding still points to `api="live"`, the guard
   forces a Realtime fallback, regardless of what `VOICE_MODEL`/MC say. Cleaner still:
   image back to `mission-control-voice-worker:realtime-backup-20260910` (tagged
   snapshot of the previous, unchanged `voice_worker/Dockerfile` build, livekit-agents
   `1.6.7`),
   `docker compose -p mission-control --env-file .env up -d --force-recreate voice-worker`
   from `.claude/worktrees/deploy-main`.
4. Proof of effect as in the rollout: the worker log shows `voice config: ... api=realtime`,
   a call works again over OpenAI Realtime.

## Context

The operator wants to switch Jarvis (the voice worker, a LiveKit agent) to OpenAI's new
full-duplex voice model `gpt-live-1` ("Live API", separate from OpenAI's previous
"Realtime API"). The Live API runs over `wss://api.openai.com/v1/live/sessions` with its
own event protocol (`session.start`/`session.started`/`session.input_audio.append`/
`session.output_audio.delta`, PCM16 24kHz mono). Unlike Realtime, the voice model is
strictly separated from the thinking/tool backend — reasoning + tool calls have to
happen somewhere else ("delegation").

LiveKit (our agent framework, `livekit-agents`) has not released the adapter yet: PR #7212
("feat: add openai gpt-live duplex support", repo `livekit/agents`) is open as of
2026-09-10, built on PR #6677 (duplex adapter core). Neither `livekit-agents` core nor
`livekit-plugins-openai` has `GPTLiveModel`/`llm.DuplexModel` on PyPI — the class exists
only in the PR branch (head SHA `de3c5ce66058c6ab437ad41f963cbaeb39046c6d`, checked via
`gh pr view 7212 -R livekit/agents --json headRefOid`).

Jarvis' thinking/tools (create_task, dispatch_to_agent, query_memory, …, ~20
`@function_tool` methods) live in `jarvis_core/` and are shared with the Telegram
channel (ADR-061). The PR offers two delegation modes:

- **`delegation="responses"`** — a backend Responses model calls the `@function_tool`
  methods EXACTLY as today with `RealtimeModel`. No rebuild of the tools needed.
- **`delegation="client"`** — the application receives the work as a `delegation_created`
  event and must drive it ITSELF (own `llm.LLM` instance, own tool loop,
  `append_commentary()` for the answer). The agent instance must carry NO
  `@function_tool` at all — passing a tool raises `RealtimeError` at session start (see
  the PR example `client_delegation.py`).

## Decision

1. **Transport choice via the `VOICE_API` env var** (`voice_worker/main.py`): `"realtime"`
   (default, unchanged behaviour) or `"live"` (`_build_live_model()` →
   `GPTLiveModel(delegation="responses", ...)`). The import of `GPTLiveModel` is wrapped in
   a `try/except ImportError` — if the plugin is missing (production image),
   `VOICE_API=live` falls back to `realtime` with a loud warning instead of crashing the
   worker.
2. **Delegation = `"responses"`**, NOT `"client"`. Client delegation would have required a
   complete rebuild of all ~20 tool handlers (own `llm.LLM`, own call loop, no
   `@function_tool` on the `Agent` instance any more) — too risky for a preliminary
   integration on a still-open, untested PR, and too large for the scope of this task.
   With `responses`, `voice_worker/main.py`'s `@function_tool` methods (create_task,
   dispatch_to_agent, query_memory, …) stay functional unchanged — proven live (see below).
3. **Backend model = `jarvis_core.frontier.resolve_model()`** (current frontier default
   `gpt-5.5`, overridable via `JARVIS_FRONTIER_MODEL`), NOT `GPTLiveModel`'s own default
   `"gpt-5.6-luna"` — a codename snapshot without documented general availability (see the
   `jarvis_core/frontier.py` docstring, as of 2026-07-10). One source of truth for "which
   model thinks for Jarvis", whether via voice tool (`ask_frontier`) or as the GPT-Live
   backend.
4. **Separate test image + test worker, production worker untouched.** The new
   `voice_worker/Dockerfile.gpt-live` installs `livekit-agents` + `livekit-plugins-openai`
   from the PR SHA via `pip install --force-reinstall --no-deps git+...` IN ADDITION to
   the normal `requirements.txt` (PyPI already has a `livekit-plugins-openai==1.8.0`
   WITHOUT `GPTLiveModel` — without `--force-reinstall` pip considers the version number
   "already satisfied" and NEVER installs the PR variant; reproduced live). The test
   container runs under its own `AGENT_NAME` (LiveKit `WorkerOptions.agent_name`) — ONLY
   explicit dispatch (`CreateAgentDispatchRequest`) reaches it; automatic dispatch (as the
   production worker without `agent_name` uses it) does not see it. This way the test
   worker can run next to the production worker without ever taking a call away from it.

## Alternatives

- **Client delegation from the start:** cleaner long term (full control over the tool loop,
  streaming answers via `append_commentary`), but requires a complete rebuild of the tool
  architecture on a PR state that can still change. Rejected for this preliminary
  integration — candidate for a later migration once #7212 is released and the delegation
  semantics are stable (see "Way back/cleanup" above).
- **Wait for the release of PR #7212:** cleaner, but the operator wants to try `gpt-live-1`
  NOW. Rejected — the separate test image isolates the risk completely from the production
  path.
- **Rebuild the same production worker** (change the Dockerfile, rebuild the container):
  forbidden for this task (the live stack must not be touched) and risky — a failed
  preliminary-plugin build would have killed Jarvis' existing voice function.

## Consequences

### Positive
- The operator can test `gpt-live-1` immediately, without risking the productive Jarvis
  voice path.
- All existing tools/persona/briefing logic work unchanged under `delegation="responses"` —
  proven live: the GPT-Live session fetched the real MC briefing via the Responses backend
  and correctly said "10 open" (open tasks) (identical path as with Realtime).
- Clean way back: `VOICE_API=realtime` (or not setting it at all) on the production image —
  does not affect the real worker, because it does not have the plugin installed at all.

### Negative
- **No release date for PR #7212** — this setup is explicitly a throwaway/preliminary state.
  Clean up (remove Dockerfile.gpt-live, switch to the released
  `livekit-agents`/`livekit-plugins-openai`) as soon as the PR is merged + released.
- **Client delegation not implemented.** Should GPT-Live's "responses" mode be
  removed/restricted in the final version, the tool loop will have to be rebuilt after all.
- **`_build_realtime_model()` is broken in `Dockerfile.gpt-live`** (verified live): the
  plugin bump to `livekit-plugins-openai==1.8.0` changes the `turn_detection` API from a
  raw `dict` to a typed object (`AttributeError: 'dict' object has no attribute
  'create_response'`) — affects ONLY the GPT-Live test image
  (`VOICE_API=realtime`/`VOICE_PROVIDER=xai` are untested/broken there), NOT the production
  image (which stays pinned at `~=1.5`, `1.6.7` runs live).
- ✅ **Requirements pin fixed (as of Polish 5, see below):** `voice_worker/requirements.txt`
  now pins `livekit-agents[openai,xai]==1.8.0` — exactly what the production build actually
  installs today (`pip freeze` against `mission-control-voice-worker-1`). The originally
  separate mini-PR #494 (`~=1.6.7`) was NOT merged — together with the consolidated
  Dockerfile (base install → force-reinstall from PR SHA for agents+openai, unchanged for
  xai) it would have produced an untested version mix. Resolved directly in this PR/ADR
  (Polish 5).

## Polish (2026-09-10, after the operator's cutover decision)

Still during the first proof round the operator decided: GPT-Live is the **replacement**
for Jarvis' voice transport, not a side runner. The production worker was switched directly
(no permanent test container any more — all further proofs run since then over short-lived
`docker run --rm` containers with their own `agent_name` that disappear after the test).
The review of this cutover (team lead + a second agent) produced four sharpenings, all in
this PR:

1. **Instructions split** (finding: the full persona including the tool-trigger table went
   out unchanged as `session.instructions` (voice layer), while the backend Responses model
   got only 4 generic sentences — yet that is where the tools are actually called). Now:
   `jarvis_core/persona.py::build_live_voice_instructions()` (short, speaking style only,
   ~150 words, NO tool rules) for the top-level agent `instructions`, and
   `build_live_delegation_instructions()` (full tool/honesty/team rules) for
   `delegation.responses.instructions`. Both stay in the same module, fed from the same
   parameters as `build_instructions()` (ADR-061 stays valid, no fork).
2. **Voice check**: `marin` (previous default) is indeed a VALID gpt-live-1 voice —
   `GPTLiveVoices` literal + `DEFAULT_VOICE = "marin"` directly in the PR code
   (`gpt_live_model.py`), not merely a documentation guess. `_resolve_live_voice()`
   validates `VOICE_VOICE_ID` against the six known names (aster, beacon, cinder, marin,
   stone, vesper) and falls back loudly to `marin` for anything unknown instead of passing
   on a probably wrong voice.
3. **Compose fix + auto-detection**: `docker-compose.yml` NEVER passed `VOICE_API` through
   to the container (only `VOICE_MODEL`/`VOICE_PROVIDER` were in the `environment:` list)
   — exactly that happened at the cutover: the container had `VOICE_MODEL=gpt-live-1` but
   no `VOICE_API`. Now fixed (`VOICE_API: ${VOICE_API:-realtime}` added) AND as a safety
   net in code: `_resolve_voice_api()` detects the `VOICE_MODEL` prefix `gpt-live`
   automatically if `VOICE_API` is missing after all (with a log), instead of silently
   sending `gpt-live-1` as an invalid Realtime model to the wrong API.
4. **ADR number**: this document was first called 082, but that number was taken by PR #491
   (runtime binding, w-voice-runtime) (merged to main as #476/082). Renamed to **083**.
   After the merge of #491 a rebase follows onto `VoiceChoice`/the `api` field from the
   runtime binding instead of the plain env variable — env then remains only a fallback.

## Polish 2 (2026-09-10, after the operator's first real call)

The operator's first call demonstrably ran over GPT-Live (duplex session, gpt-live events),
but showed two real problems: **16s** between the last user item and the first assistant
answer, and the answer sounded "AI-like as before" including an unwanted self-introduction
("I am Jarvis"). Also: "It reports right at the start (10 tasks open, operator…), that is
not natural." Four more fixes, all in PR #490:

5. **Dockerfile consolidated.** `voice_worker/Dockerfile.gpt-live` no longer exists — the
   PR-SHA install block is now part of the regular `voice_worker/Dockerfile` (the
   operator's cutover decision: no side runner, so no separate image any more). The
   build-time import check (`RUN python -c "from livekit.plugins.openai.realtime import
   GPTLiveModel..."`) stays as a hard fail — a build without the plugin never goes through.
6. **`_build_realtime_model()` fix (independent finding, w-voice confirmed reproduced
   real/unmocked):** the `livekit-plugins-openai` (1.8.0) bumped by the PR-SHA installation
   now requires a typed object (`openai.types.beta.realtime.session.TurnDetection`) for
   `turn_detection` instead of a raw dict — otherwise `AttributeError: 'dict' object has no
   attribute 'create_response'`. Affected both OpenAI and xAI Realtime (both import the same
   class). Fixed with an import fallback (typed if available, otherwise dict for older
   plugin versions) — so the documented way back `VOICE_API=realtime` now also works on
   THIS (consolidated) image, not only on the old `1.6.7` backup image. Verified live:
   unmocked `RealtimeModel(...)` construction for OpenAI AND xAI succeeded on the
   consolidated image, followed by a full LiveKit end-to-end run over
   `VOICE_API=realtime` (answer: "Yes, ready to go. I'm ready...", no errors).
7. **Latency tuning:** the backend model for the Responses delegation is now
   `_resolve_live_backend_model()` (env `JARVIS_LIVE_BACKEND_MODEL`, default
   **`gpt-5.6-luna`** — GPTLiveModel's OWN "fast mode" default, no longer
   `jarvis_core.frontier.resolve_model()`/`gpt-5.5`, a reasoning model without an effort
   limit). Additionally `reasoning={"effort":"low"}`, `text={"verbosity":"low"}`,
   `service_tier="priority"`, `max_output_tokens=400`. `JARVIS_LIVE_BACKEND_MODEL` is its
   OWN env var, separate from `JARVIS_FRONTIER_MODEL` (ask_frontier) — full duplex needs
   speed, `ask_frontier` may be slow and thorough. Latency log (`delegation_latency_s=…`,
   transport-independent via `session.on("conversation_item_added")`) measured live:
   **16s → 3.32s** (GPT-Live) vs. 5.68s (Realtime rollback) in the same test run.
8. **Instructions sharpened further** (`jarvis_core/persona.py`): the voice layer now
   explicitly gets "never introduce yourself", "stop talking immediately on interruption",
   and explicitly understands Swiss German input (the answer stays Swiss-standard German).
   The backend layer gets a new "CONFIRMATION ECHO" rule: before any stop/deploy/delete-like
   action, one sentence first reports back what is going to happen, before the tool is
   called.
9. **Greeting redesigned** (situational opening, variant b of three considered alternatives
   — see the PR description for all three): greeting + vocative, independent of the time of
   day but NO numbers any more. Only for a real reason (an approval open OR a task with
   `status="blocked"` — "failed" tasks are not in the briefing API) ONE short extra
   sentence. Rejected: (a) never mention the briefing (approvals would get lost), (c)
   Jarvis first waits 1-2s for the operator (feels like a dead line with GPT-Live). Verified
   live: "Hi, <name> – what's on? Alright, just tell me what I can help you with." (spoken in
   German) — no number, no self-introduction.

## Polish 3 (2026-09-10, operator: "should also laugh, seem natural like ChatGPT")

10. **Naturalness/expression.** Checked in the PR code (`gpt_live_types.py`/
    `gpt_live_model.py`): there is NO dedicated protocol/session field for
    emotion/expressiveness/tempo — `AudioOutput`/`AudioConfig` only know `voice` (name or
    custom voice object). The only lever is prompt text, as with OpenAI's previous Realtime
    API. `LIVE_VOICE_INSTRUCTIONS` extended accordingly: an explicit instruction to laugh/
    "haha" at something funny, filler sounds ("hm", "ah okay"), brief hesitation, pitch/tempo
    variation depending on content (faster/lighter for small talk, slower/calmer for
    numbers/warnings) — "talk like a colleague on a call, not like an assistant reading a
    screen". Live test dialog (joke prompt, ephemeral worker): the answer contained the
    instructed backchannel token verbatim ("Hmm.") and a natural follow-up question instead
    of a status-report phrasing — evidence in the PR. **Limitation:** whether gpt-live-1 also
    implements this AUDIBLY (laughter in the voice, real pitch variation) cannot be checked
    reliably from the transcript/PCM bytes — that needs the operator's ear on the next real
    call.

## Polish 4 (2026-09-10) — duplicated greeting sentence + 6-voice comparison

11. **The greeting was doubled.** Team-lead finding: "Hi, <name> – what's on? Alright, just
    tell me what I can help you with." (spoken in German) — the second sentence was pure
    filler that the voice model spontaneously appended despite the fixed greeting line
    (probably reinforced by the new naturalness instructions from Polish 3, which encourage
    more chattiness). `_build_greeting()`'s instruction sharpened: "VERBATIM and NOTHING
    ELSE — no extra sentence... even if something friendly spontaneously occurs to you".
    Verified live with 3 independent ephemeral runs AFTER the fix: all three greetings are
    exactly ONE sentence ("Hey, hello, <name>, what are you up to?" / "Hello, hey <name>,
    what's up?" / "Hey, <name>. What's up?" (all spoken in German) — the third run had
    additional text, but that was a REAL reaction to test audio actually sent along that
    collided in time with the greeting, no greeting filler any more).
12. **6-voice comparison** (protocol smoke, the same German joke prompt against each of the
    six known `GPT_LIVE_KNOWN_VOICES`): all six (aster, beacon, cinder, marin, stone, vesper)
    answer functionally identically — they accept the same protocol, deliver comparable
    latency, and all start the same programmer joke sensibly. **Honestly:**
    expressiveness/timbre/prosody cannot be compared objectively from transcript text or raw
    PCM bytes — that is a listening decision, not a measuring decision, without audio
    analysis tooling (which was not built here). **Recommendation:** keep `marin` as the
    default — it is the plugin's own default, proven in all tests so far, and the previous
    Realtime default (continuity). If the operator wants to hear another voice, that is a
    pure `VOICE_VOICE_ID` env change, no code rebuild — best A/B-tested on a real call, not
    by transcript comparison.

## Polish 5 (2026-09-10) — test isolation, audible voice samples, pin cleanup

13. **The test script did reach the prod worker after all.** Team-lead finding: an ephemeral
    test room was served by the production worker (`agent_name=""`, automatic dispatch),
    although `scripts/gpt_live_livekit_smoke.py` used `CreateAgentDispatchRequest` for its
    own `agent_name`. Cause: that ADDS a dispatch job, but does NOT prevent LiveKit's
    automatic dispatch from additionally sending every worker with an empty `agent_name`
    into the same room. Fix: the room is now created EXPLICITLY BEFOREHAND with
    `room.create_room(CreateRoomRequest(agents=[RoomAgentDispatch(...)]))` — that replaces
    automatic dispatch for the room completely. Verified live: without a registered test
    worker, `"agent_never_joined"` now comes back (the prod worker no longer joins
    automatically); with a registered test worker exactly ONE participant joins (before,
    always two).
14. **Audible voice samples instead of transcript only.** `gpt_live_protocol_smoke.py` can
    now optionally write a WAV file (second CLI argument). All six `GPT_LIVE_KNOWN_VOICES`
    recorded with the same joke prompt, `scratchpad/voices/<name>.wav` (not in the repo —
    a local file for the operator to listen to), all valid (5.2s, non-silent amplitudes
    8k-17k out of 32k checked). Expressiveness/emotion remains a listening decision, see
    point 12.
15. **Requirements pin finally solved** (team-lead finding: #494's `==1.6.7` would have
    produced an untested version mix with the consolidated Dockerfile — agents/openai are
    overwritten by PR SHA, xai is not). `voice_worker/requirements.txt` is now
    `livekit-agents[openai,xai]==1.8.0` — exactly what `pip freeze` shows in the running
    production container. Fresh, uncached build verified (the Dockerfile's own GPTLiveModel
    import check passed), both Realtime paths (OpenAI + xAI) constructed unmocked. #494 can
    be closed ("merged into #490").

## Polish 6 (2026-09-10) — merge with ADR-082 (#491), registry rebuild

PR #491 (ADR-082, "Jarvis' voice model from the runtime binding") was merged to `main` and
in parallel introduced the same basic idea as this PR — provider/model/voice from the MC
runtime binding instead of env, an `_API_TRANSPORTS` registry pattern (there with a
deliberate placeholder for `"live"`, which ADR-082 itself describes as "comes later") and
``jarvis_core/voice_provider.py`` (``VoiceChoice``, ``classify_voice_api``,
``resolve_voice_choice``, without a ``livekit`` import — testable in the normal backend
job). After the merge (16.):

16. **Old env-based selection removed.** ``_resolve_voice_api()``, ``_build_llm_model()`` and
    the standalone ``VOICE_API`` env var are completely gone — ``classify_voice_api()``
    (ADR-082) already derives the api from the model name (MC binding OR ``VOICE_MODEL`` env
    fallback, ``gpt-live-*`` → ``live``), which was objectively redundant with my own
    ``VOICE_API`` detection. ``docker-compose.yml``/``.env.example`` cleaned up accordingly
    instead of leaving a dead config line.
17. **``_API_TRANSPORTS["live"]`` hooked in** (the slot ADR-082 deliberately left open):
    ``_build_live_transport(choice, *, briefing_ctx, frontier_enabled, operator_name)`` —
    every transport builder now returns ``(llm, agent_instructions)`` instead of just
    ``llm``, because the top-level agent instructions are transport-dependent (instructions
    split, Polish 1). ``_build_realtime_transport`` adapted likewise (still returns the full
    persona). The central dispatcher is now called ``_build_transport`` (before, two
    colliding functions named ``_build_realtime_model`` — one from this PR without an
    argument, one from ADR-082 with a ``VoiceChoice`` argument; a textual merge would have
    silently overwritten both, see point 18).
18. **Voice validation switched:** ``_resolve_live_voice()`` (read ``VOICE_VOICE_ID`` directly
    from env) → ``_validate_live_voice(voice: str)`` (validates the voice already resolved by
    ``VoiceChoice.voice`` — MC binding or ``VOICE_OPENAI_VOICE_ID`` env fallback, ADR-082).
    Same logic (known 6 names, loud warning + fallback to ``marin`` for anything unknown),
    just connected to the new resolution chain.
19. **`git merge origin/main` instead of rebase** (fewer conflict surfaces with two completely
    rebuilt versions of the same file — one conflict pass instead of one per commit). Git
    reported only 2 text conflicts in ``voice_worker/main.py``, but the surrounding
    "automatically merged" sections were SEMANTICALLY broken (two ``_build_realtime_model``
    definitions, a missing ``import os``, a call without a required argument) — the whole
    module was therefore reassembled manually from both versions instead of trusting the
    text merge. Test files (``test_voice_worker_realtime_provider.py``,
    ``test_voice_worker_gpt_live_transport.py``) rewritten accordingly to the new function
    names; the previous "live api has no transport, raises on purpose" (ADR-082) is now
    "live api has a transport, builds a real GPTLiveModel".
20. **Test-run restriction (team-lead instruction, 2026-09-10):** while the operator is
    actively testing, NO runs against the local LiveKit server (an earlier ephemeral test
    room was served by the production worker, see Polish 5, point 13 — the same risk exists
    with any local LiveKit contact, regardless of the isolation fix). This merge/rebuild is
    therefore verified ONLY with unit tests (pytest in the built image) + protocol smoke
    (directly against the OpenAI API, no LiveKit contact) — no LiveKit end-to-end run for
    this point.

## Polish 7 (2026-09-10) — adversarial review (rev-490), 7 points

Review verdict: MERGEABLE AFTER FIX, 🟡 yellow, with a 🔴 reservation (finding 1). Verified
live via DB query + code reading + two pytest runs (backend venv vs. with a livekit stub) +
three sabotage probes. Full findings list in `scratchpad/review-490.md`; only the fixes here:

21. **🔴 Finding 1 — GPT-Live was OFF after deploy.** Since #491 the MC binding beats env;
    the live DB had (and without this fix still has) NO `gpt-live-*` runtime row, Jarvis was
    bound to `voice-openai`/`gpt-realtime-2.1`. Exactly inverted from the intent: MC bound →
    Realtime, MC down → GPT-Live (env fallback). Fix: new seed row `voice-openai-live`
    (`backend/config/runtimes.json`, `provider=openai`, `model_identifier=gpt-live-1`,
    idempotent by slug via `runtime_seeder.py` — inserted at the next backend start, but
    binds NOTHING automatically). **Deploy step MANDATORY** (see status above): bind Jarvis
    manually in the runtime picker to this row, then log proof `api=live source=mc` (from
    `VoiceChoice.as_log()`) on the next call. The team lead does the binding at deploy.
22. **🟡 Finding 2 — rollback image was a dead line.** `entrypoint()`'s old guard
    (`api not in _API_TRANSPORTS`) can never fire any more because `"live"` is now
    registered — the case it was built for (image without the preliminary plugin) landed
    instead in `_build_live_transport()`'s `RuntimeError` → session aborts. Guard extended by
    `choice.api == "live" and not _GPT_LIVE_AVAILABLE` → `report_voice_unsupported` + a
    FORCED Realtime `VoiceChoice` (hard-coded `openai`/`gpt-realtime-2.1`), NOT a mere
    `resolve_voice_choice(None)` call — that would have reproduced the same error with
    `VOICE_MODEL=gpt-live-1` (prod `.env`). Module docstring corrected.
23. **🟡 Finding 3 — 36 of 45 tests skipped in CI.** `voice_worker/main.py` imports
    `livekit` at module level; every test via `_import_main()` skipped silently in the backend
    venv (= CI). The reviewer's sabotage probe caught only 1 of 3 broken asserts. Fix:
    greeting, `urgent_note`, GPT-Live voice validation and the latency arithmetic moved to
    `jarvis_core/voice_greeting.py` (no `livekit` import, exactly the separation
    `voice_provider.py` already does) — the new `backend/tests/test_jarvis_voice_greeting.py`
    covers them WITHOUT a skip condition in the ordinary backend test job.
    `voice_worker/main.py` re-exports the old names (`_build_greeting`, `_urgent_note`,
    `_validate_live_voice`, `GPT_LIVE_KNOWN_VOICES`) for backward compatibility.
24. **🟡 Finding 4 — xai + gpt-live model name was a silent line.** `classify_voice_api`
    returns `"realtime"` for provider `xai` always; a `gpt-live-*` model bound to `voice-xai`
    went unchanged to the xAI plugin and was only rejected at connect. No hard stop (the
    model could theoretically exist), but a loud log warning in the xai branch of
    `_build_realtime_transport` when `choice.model` starts with `gpt-live`.
25. **🟢 Finding 5 — greeting said "evening" in the morning too.** The comment claimed
    "time-of-day dependent", but it was only cosmetic (a pure `random.choice` over all
    variants). `build_greeting()` now really uses `briefing["current_time_of_day_de"]`
    (`backend/app/routers/vault.py::_time_of_day_de`, buckets morning/noon/afternoon/
    evening/night) — time-appropriate greeting variants are mixed into the selection pool
    only at the matching time of day, "evening" can no longer fall in the morning. Test for
    it in `test_jarvis_voice_greeting.py` (positive AND negative per time of day).
26. **🟢 Finding 6 — the voice block had no honesty rule of its own.** Added to
    `LIVE_VOICE_INSTRUCTIONS`: "Never state a task/agent fact yourself — only what the backend
    actually delivered. Don't invent a status, a number, or an outcome while waiting; say
    'schau ich nach' (German: "I'll check") and wait for the real answer instead."
27. **🟢 Finding 9 — docs named the deleted `VOICE_API` variable.** `README.md:361` (line
    deleted, `JARVIS_LIVE_BACKEND_MODEL` stays), ADR header/way back above rewritten to the
    runtime binding as the actual switch, `voice_worker/Dockerfile` comment corrected,
    ADR-083 entry added to `docs/ARCHITECTURE.md`. The `xai` preload check
    (`python -c "from livekit.plugins import openai, xai"`) added to the Dockerfile again —
    it had been dropped without replacement in the consolidated build, the new check only
    tests `openai`/`GPTLiveModel`. Finding 7 (Dockerfile reservations) and finding 10 (test
    without explanatory power, `AGENT_NAME`) are deliberately documented residual risks or
    were removed during the test move (finding 3) instead of "fixed" — finding 8
    (secrets/privacy) was already green.

## References

- Affected files: `voice_worker/main.py` (VOICE_API selector, `_build_live_model`,
  `_build_llm_model`, `_resolve_live_backend_model`, `_attach_latency_logging`,
  `_build_greeting`/`_urgent_note`, typed `TurnDetection`, `AGENT_NAME`),
  `voice_worker/Dockerfile` (PR-SHA install now the regular build path —
  `Dockerfile.gpt-live` deleted), `jarvis_core/persona.py`
  (`build_live_voice_instructions`, `build_live_delegation_instructions`),
  `backend/tests/test_voice_worker_gpt_live_transport.py`, `scripts/gpt_live_protocol_smoke.py`,
  `scripts/gpt_live_livekit_smoke.py`
- External sources:
  - https://developers.openai.com/api/docs/guides/live
  - https://developers.openai.com/api/docs/guides/voice-websockets?api=live
  - https://developers.openai.com/api/docs/guides/live-delegation
  - https://developers.openai.com/api/docs/guides/live-migration
  - https://github.com/livekit/agents/pull/7212 (head SHA `de3c5ce66058c6ab437ad41f963cbaeb39046c6d`,
    checked 2026-09-10)
  - https://github.com/livekit/agents/pull/6677 (duplex adapter core, basis of #7212)
- Related ADRs: ADR-060 (VOICE_PROVIDER openai/xai), ADR-061 (jarvis_core shared package),
  ADR-062 (ask_frontier / frontier model choice), ADR-038 (rename voice agent → Jarvis)
