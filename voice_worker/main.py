"""Mission Control Voice-Worker — hosts the Jarvis agent.

Joins a LiveKit room as an agent + talks to the operator via the realtime
voice API. The hosted persona is "Jarvis" — the operator's personal concierge,
can create tasks, query status, search memory, control the agent
pipeline.

Since ADR-061 this worker is a thin wrapper: persona, tool handlers and
the MC client live in the shared package ``jarvis_core`` and are shared with the
Telegram channel. Only the LiveKit/voice-specific parts remain here:
transport model factory, the ``@function_tool`` methods (delegating to the
shared handlers) and the spoken greeting.

Tool calls go through the agent-scoped MC API with the Jarvis agent
PBKDF2 token (Boss-equivalent scopes). See ADR-038 on the rename
voice agent -> Jarvis (LiveKit / voice-worker infrastructure keeps
the name "voice").

Stack:
- livekit-agents[openai,xai] (version: see voice_worker/requirements.txt +
  voice_worker/Dockerfile — the live path below additionally force-installs
  from a LiveKit PR SHA).
- Provider/model/voice come from Jarvis' runtime binding in MC (ADR-082,
  ``GET /api/v1/agent/voice/config``, pulled per call in ``entrypoint()``) —
  switchable in the MC runtime picker like any other agent. The
  decision logic (MC beats env, env beats hardcoded default, never
  go silent) sits in ``jarvis_core.voice_provider.resolve_voice_choice``.
  `VOICE_PROVIDER`/`VOICE_MODEL`/`VOICE_*_VOICE_ID` env vars remain the
  fallback when MC does not answer or nothing is bound.
- Which WIRE PROTOCOL a provider/model pair speaks ("realtime" vs.
  "live") is classified by ``jarvis_core.voice_provider.classify_voice_api`` and
  is available as ``VoiceChoice.api``; ``_API_TRANSPORTS`` below maps each
  supported value to its builder (ADR-082 follow-up + ADR-083).
- Language: auto-detect (the model answers in the language of the input —
  German ok)

## GPT-Live transport (ADR-083)

Since 2026-09-10 Jarvis' PRODUCTIVE voice transport (operator decision: replacement,
not a side runner) for ``api="live"`` via OpenAI's **Live API**
(``gpt-live-1``, full-duplex voice model, separate from the thinking backend):

- "realtime" (``_build_realtime_transport``): as before, OpenAI/xAI realtime
  WebSocket via the livekit plugins — remains the documented way back.
- "live" (``_build_live_transport``): ``GPTLiveModel``
  (``livekit.plugins.openai.realtime.GPTLiveModel``) from
  ``livekit-plugins-openai``. Since the merge of LiveKit PR #7212 (2026-09-10)
  a regular release on PyPI from version 1.8.1 — the REGULAR
  ``voice_worker/Dockerfile`` build pulls it via the normal version pin in
  ``voice_worker/requirements.txt``, no pre-install by PR SHA any more.

Delegation: ``delegation="responses"`` — a dedicated backend responses model
(``_resolve_live_backend_model()``, default ``gpt-5.6-luna`` — latency tuning
after the operator's first call, see ``_build_live_transport()`` docstring) calls
our ``@function_tool`` methods exactly as before; Jarvis' thinking/tools
remain unchanged in ``jarvis_core``. "Client delegation" (PR example
``client_delegation.py``) requires an agent instance WITHOUT any tools (the
tools run there on a separate ``llm.LLM``, driven by the application itself
via ``delegation_created`` events) — that would have required a complete
rebuild of our ~20 tool handlers. See
``docs/decisions/083-jarvis-gpt-live-transport.md``.

If ``GPTLiveModel`` is not importable (e.g. the documented way-back image
``realtime-backup-20260910`` without the pre-install plugin block) and the binding
(MC OR the ``VOICE_MODEL`` env) still points to ``api="live"``, ``entrypoint()``
falls back with a loud warning + MC report
(``report_voice_unsupported``) to a FORCED realtime choice
(hard ``openai``/``gpt-realtime-2.1``, not just another
``resolve_voice_choice(None)`` call — that would reproduce the same error with
``VOICE_MODEL=gpt-live-1`` set) — instead of letting the worker
crash or connecting with the wrong endpoint.
"""

import logging
import os

from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
from livekit.plugins import openai, xai

from jarvis_core import frontier, mc_client, tools as jtools
from jarvis_core import voice_greeting as _voice_greeting
from jarvis_core.channels import VOICE
from jarvis_core.persona import (
    build_instructions,
    build_live_delegation_instructions,
    build_live_voice_instructions,
)
from jarvis_core.voice_greeting import build_greeting, track_latency
from jarvis_core.voice_provider import (
    VoiceChoice,
    apply_vault_keys,
    key_env_snapshot,
    resolve_live_backend_model,
    resolve_voice_choice,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("voice_worker")

# The provider keys from this container's env, as started. A key saved in the
# MC vault overrides them per call (entrypoint -> apply_vault_keys); when it
# is removed again, these come back.
_BASELINE_KEY_ENV = key_env_snapshot(os.environ)

# The GPT-Live plugin (ADR-083) comes from livekit-plugins-openai >= 1.8.1, pinned
# in voice_worker/requirements.txt. An import error is still caught
# (e.g. an older image with an older pin), so that a binding to
# ``api="live"`` then falls back loudly (instead of with a bare ImportError traceback)
# to ``realtime``.
try:
    from livekit.plugins.openai.realtime import GPTLiveModel  # type: ignore[attr-defined]
    _GPT_LIVE_AVAILABLE = True
except ImportError:
    GPTLiveModel = None  # type: ignore[assignment]
    _GPT_LIVE_AVAILABLE = False

# ADR-083 polish: livekit-plugins-openai>=~1.7 (incl. 1.8.0, which the
# live build step force-installs) tightened RealtimeModel/
# xai.RealtimeModel's turn_detection parameter from "any dict" to a
# typed object (openai.types.beta.realtime.session.TurnDetection — both
# plugins import the same class). A plain dict has since thrown on
# construction "AttributeError: 'dict' object has no attribute
# 'create_response'" (reproduced live 2026-09-10, independent of the
# GPT-Live path — also affects the realtime FALLBACK path, which must
# work on this image). The import is guarded the same way as GPTLiveModel:
# older plugin releases still accept a bare dict.
try:
    from openai.types.beta.realtime.session import TurnDetection as _TurnDetectionType
except ImportError:
    _TurnDetectionType = None  # type: ignore[assignment]

# Turn detection is identical across providers: xAI's realtime + OpenAI's
# realtime are both server-VAD compatible and accept the same structure.
_TURN_DETECTION_KWARGS = {
    "type": "server_vad",
    "threshold": 0.6,
    "prefix_padding_ms": 200,
    "silence_duration_ms": 400,
}
_TURN_DETECTION = (
    _TurnDetectionType(**_TURN_DETECTION_KWARGS)
    if _TurnDetectionType is not None
    else dict(_TURN_DETECTION_KWARGS)
)


def _build_realtime_transport(
    choice: VoiceChoice,
    *,
    briefing_ctx: str | None = None,
    frontier_enabled: bool | None = None,
    operator_name: str | None = None,
):
    """The "realtime" api: livekit's realtime plugins (openai/xai).

    Returns ``(llm, agent_instructions)`` like every transport builder in
    ``_API_TRANSPORTS`` (ADR-083 instructions split) — realtime still gets
    the full ``build_instructions()`` persona as top-level agent
    instructions (no split needed, here the ONE model calls the tools
    itself).
    """
    instructions = build_instructions(
        VOICE, briefing_ctx=briefing_ctx, frontier_enabled=frontier_enabled,
        operator_name=operator_name,
    )

    if choice.provider == "openai":
        llm = openai.realtime.RealtimeModel(
            model=choice.model or "gpt-realtime-2.1",
            voice=choice.voice,
            turn_detection=_TURN_DETECTION,
        )
        return llm, instructions

    if choice.provider == "xai":
        # model is deliberately OMITTED (not passed as None) when
        # choice.model is empty — the plugin's own default is NOT_GIVEN, and
        # the type hint does not accept None for `model` the way it does for `voice`.
        # If MC binds a model (e.g. grok-voice-think-fast-1.0 on the
        # voice-xai seed row), it MUST arrive — review finding (2026-09-10):
        # this branch previously dropped choice.model silently.
        if (choice.model or "").strip().lower().startswith("gpt-live"):
            # classify_voice_api() ALWAYS returns "realtime" for provider "xai"
            # (only OpenAI speaks Live). If someone still binds a
            # gpt-live-* model to the voice-xai row, the name lands here
            # unchanged in the xAI realtime plugin and would only be rejected on connect
            # (silent line until then) — review finding (2026-09-10).
            # No hard stop (the model COULD exist at xAI in the
            # future), but warn loudly instead of connecting silently.
            logger.warning(
                "voice-xai bound to %r, which looks like an OpenAI Live model "
                "name — xAI's Realtime plugin will very likely reject this at "
                "connect time. classify_voice_api() only recognizes gpt-live-* "
                "as 'live' for provider=openai.",
                choice.model,
            )
        kwargs: dict = {"voice": choice.voice, "turn_detection": _TURN_DETECTION}
        if choice.model:
            kwargs["model"] = choice.model
        llm = xai.realtime.RealtimeModel(**kwargs)
        return llm, instructions

    raise RuntimeError(f"Unknown voice provider {choice.provider!r} from resolve_voice_choice.")


# GPT-Live voice validation: lives in jarvis_core.voice_greeting (no
# livekit import there, ADR-083 review finding 2026-09-10 — this module
# imports livekit at module level, so EVERY test for it was silently skipped in
# CI). GPT_LIVE_KNOWN_VOICES/GPT_LIVE_DEFAULT_VOICE stay here as a re-export
# for existing code/doc references.
GPT_LIVE_KNOWN_VOICES = _voice_greeting.GPT_LIVE_KNOWN_VOICES
GPT_LIVE_DEFAULT_VOICE = _voice_greeting.GPT_LIVE_DEFAULT_VOICE
_validate_live_voice = _voice_greeting.validate_live_voice


# Backend model for the GPT-Live responses delegation. ADR-083 originally chose
# jarvis_core.frontier.resolve_model() (gpt-5.5, a
# reasoning model without effort limit) — the first real call then showed
# 16s latency between the last user item and the first assistant reply.
# GPTLiveModel's OWN default is "gpt-5.6-luna" (see DEFAULT_BACKEND_MODEL
# in gpt_live_model.py) — OpenAI's "fast mode" for exactly this
# full-duplex use case, not a mere code-name riddle as in the frontier
# context, but the live default chosen by the PR itself. JARVIS_LIVE_BACKEND_MODEL
# (default "gpt-5.6-luna") is its OWN env var, separate from
# JARVIS_FRONTIER_MODEL — the two use cases (fast voice
# delegation vs. heavy ask_frontier analysis) need different
# models, no shared config. Constant + resolver live in
# jarvis_core.voice_provider (not here) — shared with
# scripts/gpt_live_protocol_smoke.py, so that no second, drifting
# "gpt-5.5"/"gpt-5.6-luna" copy arises there (exactly that broke CI: 2026-09-10,
# backend/tests/test_no_hardcoded_models.py).
_resolve_live_backend_model = resolve_live_backend_model


def _build_live_transport(
    choice: VoiceChoice,
    *,
    briefing_ctx: str | None = None,
    frontier_enabled: bool | None = None,
    operator_name: str | None = None,
):
    """The "live" api: ``GPTLiveModel`` (ADR-083, livekit-plugins-openai >= 1.8.1).

    ``delegation="responses"``: a backend responses model runs reasoning +
    tool calls, exactly as with ``_build_realtime_transport()`` — our
    ``@function_tool`` methods work unchanged.

    Latency tuning (ADR-083 polish after the operator's first call, 16s
    response time): backend model set to ``_resolve_live_backend_model()``
    (fast-mode default ``gpt-5.6-luna`` instead of the reasoning model
    ``gpt-5.5``), ``reasoning={"effort":"low"}``, ``text={"verbosity":"low"}``,
    ``service_tier="priority"``, ``max_output_tokens=400`` — full duplex
    demands brisk answers, not exhaustive ones.

    Instructions split (ADR-083, review finding): returns ``(llm,
    agent_instructions)`` like every transport builder — the
    ``agent_instructions`` here are the SHORT voice-layer persona
    (``build_live_voice_instructions()``, style/pace/language switch, NO
    tool rules). The backend responses model separately gets its own,
    full procedure/tool/honesty instructions
    (``build_live_delegation_instructions()``), because THAT is where the tools
    are actually called.
    """
    if not _GPT_LIVE_AVAILABLE:
        raise RuntimeError(
            "voice api 'live' but GPTLiveModel is not importable — this "
            "image has an older livekit-plugins-openai than the 1.8.1 pin "
            "in voice_worker/requirements.txt. Rebuild the image, or "
            "rebind the runtime to a 'realtime' api."
        )
    if not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError(
            "voice api 'live' but OPENAI_API_KEY is not set. GPT-Live needs "
            "an OpenAI key (same as the 'openai' realtime provider)."
        )
    voice = _validate_live_voice(choice.voice)
    model = choice.model or "gpt-live-1"
    backend_model = _resolve_live_backend_model()
    llm = GPTLiveModel(
        model=model,
        voice=voice,
        delegation="responses",
        responses_options={
            "model": backend_model,
            "instructions": build_live_delegation_instructions(
                briefing_ctx=briefing_ctx,
                frontier_enabled=frontier_enabled,
                operator_name=operator_name,
            ),
            "reasoning": {"effort": "low"},
            "text": {"verbosity": "low"},
            "service_tier": "priority",
            "max_output_tokens": 400,
        },
    )
    instructions = build_live_voice_instructions(operator_name)
    return llm, instructions


#: Which ``VoiceChoice.api`` values this worker image can actually build a
#: transport for. Each builder takes ``(choice, *, briefing_ctx,
#: frontier_enabled, operator_name)`` and returns ``(llm,
#: agent_instructions)`` — both transport-dependent (ADR-083 Instructions-
#: Split). A value ``classify_voice_api`` can produce but that has no entry
#: here (future apis) is entrypoint()'s job to catch BEFORE reaching
#: ``_build_transport`` — see the guard there.
_API_TRANSPORTS = {
    "realtime": _build_realtime_transport,
    "live": _build_live_transport,
}


def _build_transport(
    choice: VoiceChoice,
    *,
    briefing_ctx: str | None = None,
    frontier_enabled: bool | None = None,
    operator_name: str | None = None,
):
    """Builds transport LLM + agent instructions from an already decided
    ``VoiceChoice``.

    The decision WHICH provider/model/voice/api lives in
    ``jarvis_core.voice_provider.resolve_voice_choice`` (ADR-082, MC runtime
    binding beats env) — only the livekit/GPTLive plugin
    setup remains here, which this module deliberately carries as the only livekit import
    (see voice_provider docstring: separation because of the silently skipped
    worker tests, memory 2026-08-21).

    Expects an already api-checked ``choice`` (entrypoint() falls back to
    a supported value BEFORE this is called) — the
    RuntimeError below is the last line of defence, not a normal path.
    """
    logger.info(choice.as_log())

    builder = _API_TRANSPORTS.get(choice.api)
    if builder is None:
        raise RuntimeError(
            f"No transport for voice api {choice.api!r} — entrypoint() should "
            f"have fallen back before reaching this point."
        )
    return builder(
        choice, briefing_ctx=briefing_ctx, frontier_enabled=frontier_enabled,
        operator_name=operator_name,
    )


class VoiceAssistant(Agent):
    """Jarvis — the operator's personal voice assistant.

    Persona + tool logic come from ``jarvis_core`` (ADR-061); the
    ``@function_tool`` methods here are thin delegations to the shared
    handlers with ``channel=VOICE``. So voice behaves identically to the
    Telegram channel (same truth), just over a different transport model.
    """

    def __init__(
        self,
        voice_choice: VoiceChoice,
        briefing: dict | None = None,
        operator_name: str | None = None,
    ) -> None:
        # Low-latency turn detection: short silence window so the operator gets
        # answers faster (default is ~700ms, we go to 400ms).
        # OpenAI + xAI realtime both accept the same TurnDetection structure
        # (_TURN_DETECTION above, provider-agnostic).
        briefing_ctx = self._format_briefing_as_context(briefing) if briefing else None
        frontier_on = frontier.is_tool_enabled()
        # _build_transport() returns (llm, agent_instructions): the top-level
        # agent instructions are transport-dependent (ADR-083 instructions
        # split — realtime gets the full persona, live gets the short
        # voice-layer persona, while with live the full procedure rules
        # go to the backend responses model instead).
        llm, agent_instructions = _build_transport(
            voice_choice, briefing_ctx=briefing_ctx, frontier_enabled=frontier_on,
            operator_name=operator_name,
        )
        super().__init__(instructions=agent_instructions, llm=llm)
        # ask_frontier is gated by JARVIS_FRONTIER_ENABLED (default off, ADR-062):
        # if it is off, remove the tool from the LiveKit schema so that the
        # realtime model cannot even offer/call it (the persona passage
        # above is already conditional). Fail-soft: if the livekit API changes,
        # the gate check in jarvis_core.tools.dispatch applies in addition.
        if not frontier_on:
            try:
                remaining = [t for t in self.tools if getattr(t, "name", None) != "ask_frontier"]
                if len(remaining) != len(self.tools):
                    self.update_tools(remaining)
            except Exception as e:  # noqa: BLE001 — never block session start on this
                logger.warning("Could not strip ask_frontier tool from voice schema: %s", e)

    @staticmethod
    def _format_briefing_as_context(b: dict) -> str:
        """Render a briefing dict as compact Markdown for the realtime system prompt.

        Delegates to the shared jarvis_core formatter (ADR-061) so Voice and
        Telegram render the same age-annotated, honesty-preserving briefing text.
        """
        return jtools.format_briefing_as_context(b)

    # ── Tool delegations ─────────────────────────────────────────────────
    # Each method passes its arguments on to the shared jarvis_core handler
    # (channel=VOICE). Signature + docstring stay rich, because the
    # realtime model derives the tool schema from them.

    @function_tool
    async def create_task(
        self,
        title: str,
        description: str = "",
        assigned_agent_name: str | None = None,
        priority: str = "medium",
    ) -> dict:
        """Erstellt einen MC-Task. assigned_agent_name optional (z.B. 'Cody'),
        sonst geht der Task an Boss zur Orchestrierung. Priority: low|medium|high|critical.
        """
        return await jtools.dispatch("create_task", mc_client, VOICE, {
            "title": title, "description": description,
            "assigned_agent_name": assigned_agent_name, "priority": priority,
        })

    @function_tool
    async def dispatch_to_agent(
        self,
        agent_name: str,
        instruction: str,
        priority: str = "medium",
    ) -> dict:
        """Weist einem Agenten SOFORT einen Auftrag zu, sodass er direkt loslegt.

        Anders als create_task (Backlog-Eintrag an Boss) startet dies den genannten
        Agenten unmittelbar ueber den normalen MC-Dispatch. agent_name ist Pflicht.

        Args:
            agent_name: Realer Agent (Cody, Sparky, Rex, …).
            instruction: Was der Agent tun soll — klar und vollstaendig.
            priority: low | medium | high | critical.
        """
        return await jtools.dispatch("dispatch_to_agent", mc_client, VOICE, {
            "agent_name": agent_name, "instruction": instruction, "priority": priority,
        })

    @function_tool
    async def ask_frontier(self, question: str, context_hint: str | None = None) -> dict:
        """Delegiert eine schwere Frage (Analyse/Planung/Wissen) an ein starkes Denk-Modell.

        Kuendige es kurz an ('einen Moment, ich denk kurz nach') und gib die Antwort
        danach in eigenen Worten kompakt wieder — nicht wie ein Dokument vorlesen.

        Args:
            question: Die Frage, die echtes Nachdenken braucht.
            context_hint: Optionaler Zusatzkontext.
        """
        return await jtools.dispatch("ask_frontier", mc_client, VOICE, {
            "question": question, "context_hint": context_hint,
        })

    @function_tool
    async def list_open_tasks(self) -> dict:
        """Listet alle offenen Aufgaben (inbox/in_progress/blocked/review)."""
        return await jtools.dispatch("list_open_tasks", mc_client, VOICE, {})

    @function_tool
    async def list_tasks(self, status: str | None = None, limit: int = 10) -> dict:
        """Listet Tasks, optional nach Status (auch 'done')."""
        return await jtools.dispatch(
            "list_tasks", mc_client, VOICE, {"status": status, "limit": limit}
        )

    @function_tool
    async def get_task_result(self, query: str) -> dict:
        """Das Ergebnis eines (auch abgeschlossenen) Tasks."""
        return await jtools.dispatch(
            "get_task_result", mc_client, VOICE, {"query": query}
        )

    @function_tool
    async def task_progress(self, query: str) -> dict:
        """Fortschritt eines laufenden Tasks."""
        return await jtools.dispatch(
            "task_progress", mc_client, VOICE, {"query": query}
        )

    @function_tool
    async def read_briefing(self) -> dict:
        """Liest das echte Morgenbriefing-Dokument vor."""
        return await jtools.dispatch("read_briefing", mc_client, VOICE, {})

    @function_tool
    async def get_agent_status(self, agent_name: str | None = None) -> dict:
        """Status eines bestimmten Agents oder Uebersicht aller Agents."""
        return await jtools.dispatch("get_agent_status", mc_client, VOICE,
                                     {"agent_name": agent_name})

    @function_tool
    async def query_memory(self, query: str) -> dict:
        """Sucht in der Knowledge-Base. Nutze fuer Recall (z.B. 'was haben wir letzte Woche entschieden')."""
        return await jtools.dispatch("query_memory", mc_client, VOICE, {"query": query})

    @function_tool
    async def write_note(
        self,
        content: str,
        type: str = "note",
        tags: list[str] | None = None,
        title: str | None = None,
    ) -> dict:
        """Speichere eine Notiz/Lesson/Insight ins Vault.

        Args:
            content: Markdown-Inhalt (was gemerkt werden soll)
            type: lesson | decision | knowledge | reference | journal | concept | weekly_review | note
            tags: optionale Tags (z.B. ["vault", "voice"])
            title: optionaler Titel (sonst aus erster Zeile von content abgeleitet)
        """
        return await jtools.dispatch("write_note", mc_client, VOICE, {
            "content": content, "type": type, "tags": tags, "title": title,
        })

    @function_tool
    async def search_notes(
        self,
        query: str,
        agent: str | None = None,
        type: str | None = None,
        limit: int = 5,
    ) -> dict:
        """Suche im Vault (FTS5 Full-Text-Search).

        Args:
            query: Such-Begriff oder Frage
            agent: Filter auf Notes eines bestimmten Agents (optional, z.B. "sparky")
            type: Filter auf Note-Type (lesson | decision | knowledge | ...)
            limit: max Treffer (default 5, max 20)
        """
        return await jtools.dispatch("search_notes", mc_client, VOICE, {
            "query": query, "agent": agent, "type": type, "limit": limit,
        })

    @function_tool
    async def briefing(self) -> dict:
        """Pre-Session Briefing aus Vault — was laeuft, was ist neu, was offen.

        Wird automatisch beim Session-Start gerufen — laesst sich aber auch
        explizit triggern ('was laeuft gerade', 'gib mir ein Briefing').
        """
        return await jtools.dispatch("briefing", mc_client, VOICE, {})

    @function_tool
    async def deliver_to_telegram(
        self,
        query: str,
        force_path: str | None = None,
        caption: str | None = None,
    ) -> dict:
        """Schickt eine Datei aus dem Brain (PDF / Screenshot / Doc) auf Telegram.

        Nutze diese Funktion bei einem expliziten 'schick mir das auf
        Telegram' oder 'ich brauch die Datei aufs Handy'. Vorher selber
        per search_notes() den passenden Treffer suchen.

        Args:
            query: Such-Stichwort (z.B. "wetterbericht staufen").
            force_path: Ist DIE Datei schon explizit gewaehlt,
                den vault_path direkt setzen — die Suche wird übersprungen.
            caption: Optionaler Begleittext auf Telegram.

        Verhalten:
        - 0 Treffer → 'nothing_found', schlag vor recherchieren zu lassen
        - 1 Treffer ODER klarer Top-Hit → sofort schicken + Bestätigung sprechen
        - 2+ aehnliche Treffer → 'ambiguous' + Kandidaten, nach der Wahl
          dann mit force_path nochmal aufrufen
        """
        return await jtools.dispatch("deliver_to_telegram", mc_client, VOICE, {
            "query": query, "force_path": force_path, "caption": caption,
        })

    @function_tool
    async def show_memory(self, query: str) -> dict:
        """Zeigt eine Vault-Notiz als Card im Voice-Drawer.

        Args:
            query: Stichworte (1-3 Begriffe, NICHT volle Saetze).
        """
        return await jtools.dispatch("show_memory", mc_client, VOICE, {"query": query})

    @function_tool
    async def show_url(self, url: str, title: str | None = None) -> dict:
        """Zeigt eine externe URL als Card im Voice-Drawer.

        Args:
            url: Vollstaendige URL (https://...)
            title: Optional Anzeige-Titel.
        """
        return await jtools.dispatch("show_url", mc_client, VOICE, {"url": url, "title": title})

    @function_tool
    async def show_file(self, query: str) -> dict:
        """Zeigt eine Vault-Datei (PDF/Image/Doc) als Card im Drawer.

        Args:
            query: Stichworte zur gesuchten Datei.
        """
        return await jtools.dispatch("show_file", mc_client, VOICE, {"query": query})

    @function_tool
    async def show_task(self, task_id: str | None = None, query: str | None = None) -> dict:
        """Zeigt einen Task als Card im Voice-Drawer.

        Args:
            task_id: UUID eines bekannten Tasks (bevorzugt wenn du sie hast).
            query: Such-String falls keine task_id da ist.
        """
        return await jtools.dispatch("show_task", mc_client, VOICE,
                                     {"task_id": task_id, "query": query})

    @function_tool
    async def highlight_graph(
        self,
        agent: str | None = None,
        type: str | None = None,
        tag: str | None = None,
    ) -> dict:
        """Hebt Memory-Graph-Nodes im Frontend hervor, die zum Filter passen.

        Mindestens EIN Filter muss gesetzt sein.

        Args:
            agent: Agent-Slug (sparky, cody, rex, …)
            type: lesson | decision | knowledge | reference | journal | concept
            tag: Einzelner Tag-Filter
        """
        return await jtools.dispatch("highlight_graph", mc_client, VOICE,
                                     {"agent": agent, "type": type, "tag": tag})


async def entrypoint(ctx: JobContext) -> None:
    """LiveKit worker entrypoint — called per Jarvis session."""
    logger.info("Jarvis session starting, room=%s", ctx.room.name)
    await ctx.connect()

    # Pull the MC runtime binding BEFORE building the model (ADR-082) — LiveKit gives
    # a fresh room per call, so a switch in the runtime picker takes effect
    # from the next call without a container restart. Fail-soft: mc_config
    # stays None on a backend outage, resolve_voice_choice then falls back to the
    # env defaults (raises only if there is really no API key).
    # Keys saved in the MC vault win over this container's env (ADR-093);
    # without one the env the container started with stays in place.
    apply_vault_keys(
        await mc_client.voice_credentials(), env=os.environ, baseline=_BASELINE_KEY_ENV
    )
    mc_config = await mc_client.voice_config()
    voice_choice = resolve_voice_choice(mc_config)

    # Clean rejection instead of a silent failure (ADR-082 follow-up, ADR-083
    # review finding 2026-09-10). Two cases, both must be caught
    # BEFORE _build_transport runs:
    #
    # (a) The binding points to an api for which _API_TRANSPORTS has no
    #     builder at all (a future api value that classify_voice_api already
    #     knows, but this image does not build yet). Currently unreachable
    #     (both current values "realtime"/"live" are registered), stays
    #     as a line of defence for a future third value.
    #
    # (b) api == "live", but GPTLiveModel is not importable on THIS image
    #     (no pre-install plugin build step, e.g. the
    #     documented way-back image realtime-backup-20260910). Previously
    #     this ENDED in _build_live_transport()'s RuntimeError, because
    #     "live" has long been registered in _API_TRANSPORTS — the old guard
    #     (only "api not in _API_TRANSPORTS") can NEVER catch this case any more.
    #     resolve_voice_choice(None) alone is NOT enough as a fix: the prod .env
    #     has VOICE_MODEL=gpt-live-1 set, so the plain env fallback
    #     classifies api="live" again — the same error would be right
    #     back. Hence a FORCED realtime choice here that ignores every
    #     model-name signal (MC AND env).
    if voice_choice.api not in _API_TRANSPORTS or (
        voice_choice.api == "live" and not _GPT_LIVE_AVAILABLE
    ):
        logger.error(
            "voice api %r (provider=%s, model=%s) not supported by this "
            "worker image — forcing a realtime fallback so Jarvis never "
            "goes silent (a plain env re-resolve is not enough here, see "
            "code comment)",
            voice_choice.api, voice_choice.provider, voice_choice.model,
        )
        await mc_client.report_voice_unsupported(
            provider=voice_choice.provider, model=voice_choice.model, api=voice_choice.api,
        )
        voice_choice = VoiceChoice(
            provider="openai",
            model="gpt-realtime-2.1",
            voice=(voice_choice.voice or "marin"),
            source="live-unavailable-fallback",
            api="realtime",
        )

    # Pre-fetch briefing so the realtime model has fresh context before the
    # operator's first utterance. Fail-soft: if MC backend is down we still start
    # the session — the operator just won't get the adaptive greeting.
    briefing: dict | None = None
    try:
        briefing = await mc_client.vault_briefing()
        logger.info(
            "Pre-session briefing: %d open tasks, %d approvals, time=%s",
            len(briefing.get("open_tasks", []) if briefing else []),
            briefing.get("open_approvals_count", 0) if briefing else 0,
            briefing.get("current_time_of_day_de", "?") if briefing else "?",
        )
    except Exception as e:  # noqa: BLE001 — fail-soft on briefing
        logger.warning("Briefing fetch failed (non-fatal): %s", e)
        briefing = None

    # Display name for the salutation (persona + greeting). Fail-soft in
    # mc_client.get_operator: without a name the persona stays neutral and the
    # greeting omits the salutation.
    operator = await mc_client.get_operator()
    operator_name = operator.get("name") if operator.get("ok") else None

    session = AgentSession()
    _attach_latency_logging(session)
    await session.start(
        agent=VoiceAssistant(voice_choice, briefing=briefing, operator_name=operator_name),
        room=ctx.room,
    )

    # Adaptive greeting with briefing snapshot (see greeting pool below).
    await session.generate_reply(instructions=_build_greeting(briefing, operator_name))


def _attach_latency_logging(session: AgentSession) -> None:
    """Measures + logs the delay between the last user item and the
    first assistant reply per conversation round (ADR-083 polish).

    Concrete trigger: the operator's first GPT-Live call showed 16s between a short
    spoken request and Jarvis' reply — with that number alone in the transcript it was
    unclear whether that was the backend delegation or something else. From now on
    ``delegation_latency_s=…`` appears per round in the log, whether realtime or
    GPT-Live (``session.on("conversation_item_added")`` is transport-
    independent — no GPT-Live-specific hook needed).

    The actual latency arithmetic is ``jarvis_core.voice_greeting.
    track_latency()`` (pure, livekit-free, ADR-083 review finding — now runs
    in the ordinary backend test job instead of silently skipping). Only the
    livekit-specific event handling + logging remains here.

    Fail-soft: an error here must never stop the session.
    """
    state: dict[str, float | None] = {"last_user_at": None}

    def _on_item(event) -> None:  # ConversationItemAddedEvent, lazy-typed to
        try:                       # avoid importing voice-internal event types
            role = getattr(event.item, "role", None)
            ts = float(getattr(event, "created_at", 0.0) or 0.0)
            state["last_user_at"], latency = track_latency(state["last_user_at"], role, ts)
            if latency is not None:
                logger.info("delegation_latency_s=%.2f", latency)
        except Exception as e:  # noqa: BLE001 — logging must never break the call
            logger.debug("latency logging hook failed (non-fatal): %s", e)

    session.on("conversation_item_added", _on_item)


# Greeting: lives in jarvis_core.voice_greeting (no livekit import there,
# ADR-083 review finding 2026-09-10) — build_greeting/urgent_note now run
# in the ordinary backend test job instead of silently skipping. _urgent_note stays
# here as a re-export for existing doc references.
_urgent_note = _voice_greeting.urgent_note
_build_greeting = build_greeting


if __name__ == "__main__":
    # AGENT_NAME (optional, default unset): empty = automatic dispatch, like
    # the production worker today (LiveKit dispatches every new room job to
    # every worker without agent_name). Set = ONLY explicit dispatch
    # (RoomConfiguration.agents=[{agent_name: ...}] or CreateDispatch API)
    # reaches this worker — so a test worker can run ALONGSIDE the
    # production worker without snatching calls from it (see
    # docs/decisions/083-jarvis-gpt-live-transport.md).
    agent_name = os.environ.get("AGENT_NAME", "").strip()
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, agent_name=agent_name))
