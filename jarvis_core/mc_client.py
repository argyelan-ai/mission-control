"""Tool bridge: makes authenticated API calls against the MC backend on behalf
of the Jarvis agent.

Shared (ADR-061) between the ``voice_worker`` (LiveKit host) and the backend
(Telegram inbound). Both channels run Jarvis tool calls through the same
agent-scoped path /api/v1/agent/* — no auth bypass, no direct DB.

Base URL + token come from the environment and differ per process:
- voice_worker: ``MC_BACKEND_URL=http://backend:8000`` (Docker-Netz).
- backend (self-call): ``MC_BACKEND_URL=http://localhost:8000``.

Uses the Jarvis agent PBKDF2 token (env ``JARVIS_AGENT_TOKEN`` with
``VOICE_AGENT_TOKEN`` as legacy fallback for bootstrap phases where the
.env has not been updated yet — see ADR-038). The Boss-equivalent
scopes (see agent.scopes) apply to all calls.
"""

import logging
import os
from typing import Any

import httpx

logger = logging.getLogger("voice_worker.mc_client")

MC_BACKEND_URL = os.environ.get("MC_BACKEND_URL", "http://backend:8000")
# ADR-038: the token var name is now JARVIS_AGENT_TOKEN. VOICE_AGENT_TOKEN
# is kept as a fallback for one release cycle so that a not-yet-updated
# .env does not cause a 401 loop. If only one is set we use that one;
# if both are set the new name wins.
JARVIS_AGENT_TOKEN = (
    os.environ.get("JARVIS_AGENT_TOKEN")
    or os.environ.get("VOICE_AGENT_TOKEN")
    or ""
)
JARVIS_BOARD_ID = os.environ.get(
    "JARVIS_BOARD_ID",
    os.environ.get("VOICE_BOARD_ID", "7bd0be90-c45a-4a15-9037-ebb72f15ba09"),
)  # mc-dev

# Jarvis-Agent hat board_id = mc-dev gesetzt (siehe Jarvis DB-Eintrag).
# Tool-Routen schicken explizit darauf, damit Scopes greifen.

_client = httpx.AsyncClient(
    base_url=MC_BACKEND_URL,
    headers={"Authorization": f"Bearer {JARVIS_AGENT_TOKEN}"},
    timeout=15.0,
)


# German + English stop words that the operator throws in while speaking but
# that contribute nothing to the vault FTS5 search. Deliberately kept small —
# we do NOT want to throw out semantically important words (e.g. "morgen"
# is in here, but "Morgen-Briefing" has the hyphen token "morgen"
# that is CONTENT; the heuristic below handles the special case: if the
# query becomes empty after filtering, we return the original query).
_STOPWORDS = frozenset({
    # Articles + demonstratives
    "der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einer",  # lang-de-ok
    "eines", "ne", "nem",
    # Pronouns / possessives
    "ich", "du", "er", "sie", "es", "wir", "ihr", "mich", "dich", "mir", "dir",  # lang-de-ok
    "uns", "euch", "sich", "mein", "meine", "dein", "deine",
    # Auxiliary verbs
    "ist", "sind", "war", "waren", "bin", "bist", "hab", "habe", "hat", "hatte",  # lang-de-ok
    "wird", "werde", "wurden",
    # Conjunctions / particles
    "und", "oder", "aber", "denn", "sondern", "weil", "dass", "ob", "wenn",  # lang-de-ok
    "noch", "auch", "nur", "ganz", "gar", "schon", "halt", "eben", "ja", "doch",  # lang-de-ok
    # Prepositions
    "auf", "an", "in", "zu", "von", "mit", "bei", "fuer", "für", "aus", "nach",  # lang-de-ok
    "über", "ueber", "unter", "vor", "ohne", "bis", "durch",  # lang-de-ok
    # Question words (the EMPTY question rarely interests us — the CONTENT counts)
    "was", "wer", "wie", "wo", "wann", "wieso", "warum", "welche", "welcher",
    "welches",
    # Politeness + voice filler phrases
    "bitte", "danke", "mal", "etwas", "ein", "paar", "kannst", "könntest",  # lang-de-ok
    "koenntest", "zeig", "zeige", "such", "suche", "finde", "gib", "sag",
    "erzähl", "erzaehl", "such", "look",  # lang-de-ok
    # Temporal modifiers
    "heutig", "heutige", "heutiges", "letzt", "letzte", "letzter", "letzten",
    "gestern",
    # Generic / empty modifiers
    "nicht", "nichts", "alles", "alle", "etwas", "irgend", "irgendwas",  # lang-de-ok
    "irgendwie", "mehr", "weniger",
    # English equivalents (the operator switches language)
    "the", "a", "an", "is", "are", "was", "were", "and", "or", "but",
    "for", "of", "to", "in", "on", "at", "with", "from", "this", "that",
    "what", "who", "how", "when", "where", "why", "please", "show", "find",
    "search", "give", "tell",
})


def _smart_query(q: str) -> tuple[str, bool]:
    """Reduces a voice phrase to search-friendly keywords.

    The operator speaks in sentences — Jarvis sends those straight to FTS5, which
    with AND semantics returns 0 hits if even one irrelevant
    word (e.g. "heutiges") appears nowhere in the vault. Heuristic:

    1. Lowercase + split into word tokens (alpha + hyphen/underscore).
    2. Filter out stop words.
    3. If ≥ 2 tokens remain → separate words with commas (FTS5
       gets them as separate phrases, the index.search sanitizer
       turns that into AND — the strict variant).
    4. Additionally returns a flag ``or_fallback_useful`` so the caller
       knows: on 0 hits a second attempt with OR is worthwhile.
    5. If NOTHING is left after filtering → return the original (the operator
       only said a single stop word, we do not want to delete that).
    """
    import re
    raw = (q or "").strip()
    if not raw:
        return raw, False
    # Tokens: alphanumeric + hyphen/underscore (so that "morgen-briefing"
    # stays one token). Periods/commas etc. are dropped.
    tokens = re.findall(r"[\wäöüÄÖÜß][\wäöüÄÖÜß\-_]*", raw, flags=re.UNICODE)  # lang-de-ok
    if not tokens:
        return raw, False
    kept = [t for t in tokens if t.lower() not in _STOPWORDS and len(t) >= 2]
    if not kept:
        # Pure stop-word query? Keep the original as fallback.
        return raw, False
    cleaned = " ".join(kept)
    or_fallback_useful = len(kept) >= 2
    return cleaned, or_fallback_useful


async def _resolve_agent_id(name: str | None) -> tuple[str | None, str | None]:
    """Resolves an agent name → (agent_id, canonical_name).

    Case-insensitive + Levenshtein-ish fuzzy match (single-char distance) so
    that STT errors like "Kodi"→"Cody" or "Spaki"→"Sparky" still match.
    Returns (None, None) if nothing is found.
    """
    if not name:
        return None, None
    resp = await _client.get(f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/agents")
    if resp.status_code != 200:
        return None, None
    agents = resp.json()
    target = name.strip().lower()

    # 1) exact case-insensitive match
    for a in agents:
        if a.get("name", "").lower() == target:
            return a["id"], a["name"]

    # 2) single-char edit distance (handles STT confusion: cody/kodi, neo/neu)
    def _close(a: str, b: str) -> bool:
        if abs(len(a) - len(b)) > 1:
            return False
        if a == b:
            return True
        # one substitution
        if len(a) == len(b):
            diffs = sum(1 for x, y in zip(a, b) if x != y)
            return diffs == 1
        # one insertion/deletion
        short, long = (a, b) if len(a) < len(b) else (b, a)
        i = j = diffs = 0
        while i < len(short) and j < len(long):
            if short[i] != long[j]:
                diffs += 1
                if diffs > 1:
                    return False
                j += 1
            else:
                i += 1
                j += 1
        return True

    for a in agents:
        if _close(a.get("name", "").lower(), target):
            return a["id"], a["name"]

    return None, None


async def _find_board_lead() -> tuple[str | None, str | None]:
    """Fetches the board-lead agent as fallback for unclear task assignments."""
    resp = await _client.get(f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/agents")
    if resp.status_code != 200:
        return None, None
    agents = resp.json()
    for a in agents:
        if a.get("is_board_lead"):
            return a["id"], a["name"]
    return None, None


async def create_task(
    title: str,
    description: str = "",
    assigned_agent_name: str | None = None,
    priority: str = "medium",
) -> dict[str, Any]:
    """Creates an MC task.

    - If assigned_agent_name is set + recognised → assigned directly.
    - If assigned_agent_name is None OR not recognised → the board lead (Boss) gets
      it for orchestration. NEVER assign to the Jarvis agent itself.

    Otherwise the backend defaults to agent.id (Jarvis) — see agent_task_status.py:1016.
    Hence an explicit assigned_agent_id MUST be passed here.
    """
    assigned_id: str | None = None
    canonical_name: str | None = None
    if assigned_agent_name:
        assigned_id, canonical_name = await _resolve_agent_id(assigned_agent_name)
        if assigned_id is None:
            logger.warning(
                "create_task: agent_name=%r not recognised — falling back to board lead",
                assigned_agent_name,
            )

    fallback_used = False
    if not assigned_id:
        assigned_id, canonical_name = await _find_board_lead()
        fallback_used = True
        if not assigned_id:
            return {
                "ok": False,
                "error": "No board lead found on this board — task cannot be assigned.",
            }

    payload = {
        "title": title,
        "description": description,
        "priority": priority,
        "assigned_agent_id": assigned_id,
    }

    resp = await _client.post(
        f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/tasks",
        json=payload,
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "ok": True,
        "task_id": data.get("id"),
        "title": data.get("title"),
        "assigned_to": canonical_name,
        "note": (
            f"Name '{assigned_agent_name}' nicht erkannt — an Board Lead ({canonical_name}) delegiert."
            if fallback_used and assigned_agent_name
            else None
        ),
    }


async def dispatch_to_agent(
    agent_name: str,
    instruction: str,
    priority: str = "medium",
) -> dict[str, Any]:
    """IMMEDIATELY assigns a job to a specific agent (ADR-062).

    Difference to ``create_task``:
    - ``create_task`` falls back to the board lead (Boss) for an unknown/missing
      assignee → backlog/orchestration.
    - ``dispatch_to_agent`` needs a REAL agent. If the name is not recognised,
      there is NO silent fallback — instead a clear error, so that Jarvis asks
      back instead of going the wrong way.

    The actual dispatch (session start of the agent) happens in the backend:
    ``POST /boards/{board}/tasks`` with ``assigned_agent_id != creator`` directly
    triggers the CLI-bridge dispatch in the agent-scoped router (no auth bypass,
    no direct DB, no new endpoint). The backend's response contains a
    ``dispatch`` field with the status ({status: dispatched|blocked|...}), which we
    pass through unchanged so that Jarvis can honestly tell the operator whether the
    agent really got going or (e.g. offline) is stuck in the queue.
    """
    assigned_id, canonical_name = await _resolve_agent_id(agent_name)
    if assigned_id is None:
        return {
            "ok": False,
            "reason": "agent_not_found",
            "requested": agent_name,
            "error": f"Agent '{agent_name}' not recognised — who should the job go to?",
        }

    payload = {
        "title": instruction,
        "description": instruction,
        "priority": priority,
        "assigned_agent_id": assigned_id,
    }
    resp = await _client.post(
        f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/tasks",
        json=payload,
    )
    resp.raise_for_status()
    data = resp.json()
    dispatch = data.get("dispatch") or {}
    return {
        "ok": True,
        "task_id": data.get("id"),
        "agent": canonical_name,
        "dispatch_status": dispatch.get("status"),
        "dispatch": dispatch,
    }


#: Statuses that count as "open". There is no server-side collective filter
#: for it (the endpoint only knows a single ?status=), so this one case
#: stays client-side.
_OPEN_STATUSES = ("inbox", "in_progress", "blocked", "review")


async def list_tasks(status: str | None = None, limit: int = 10) -> dict[str, Any]:
    """Tasks of the Jarvis board, optionally filtered by status.

    ``status=None`` → open tasks only (previous behaviour of
    list_open_tasks). A concrete status (e.g. "done") is passed to the backend
    as a query param instead of being filtered client-side from one page —
    otherwise older tasks would be unreachable.
    """
    limit = max(1, min(int(limit or 10), 50))
    params: dict[str, Any] = {"limit": limit}
    if status:
        params["status"] = status
    resp = await _client.get(
        f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/tasks", params=params
    )
    resp.raise_for_status()
    tasks = resp.json()
    if not status:
        tasks = [t for t in tasks if t.get("status") in _OPEN_STATUSES]
    tasks = tasks[:limit]
    return {
        "ok": True,
        "count": len(tasks),
        "tasks": [
            {
                "id": t.get("id"),
                "title": t.get("title"),
                "status": t.get("status"),
                "assignee": t.get("assigned_agent_name") or "unassigned",
            }
            for t in tasks
        ],
    }


async def list_open_tasks() -> dict[str, Any]:
    """Rueckwaertskompatibler Alias — ruft list_tasks() ohne Status."""
    return await list_tasks()


async def get_agent_status(agent_name: str | None = None) -> dict[str, Any]:
    """Status of one agent or an overview of all."""
    resp = await _client.get(f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/agents")
    resp.raise_for_status()
    agents = resp.json()

    if agent_name:
        for a in agents:
            if a.get("name", "").lower() == agent_name.lower():
                return {
                    "ok": True,
                    "name": a.get("name"),
                    "status": a.get("status"),
                    "current_task": a.get("current_task_id"),
                }
        return {"ok": False, "error": f"Agent '{agent_name}' nicht gefunden"}

    # Overview
    return {
        "ok": True,
        "summary": [
            {"name": a.get("name"), "status": a.get("status")}
            for a in agents
        ],
    }


async def get_operator() -> dict[str, Any]:
    """GET /api/v1/agent/operator — display name of the operator for the salutation.

    Fail-soft: every error becomes {"ok": False}, so that the agent also starts
    when the backend is down (then the neutral salutation in the persona applies).
    """
    try:
        resp = await _client.get("/api/v1/agent/operator")
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code}
        return resp.json()
    except Exception as e:  # noqa: BLE001 — fail-soft, salutation is not critical
        logger.warning("get_operator failed: %s", e)
        return {"ok": False, "error": str(e)}


async def voice_config() -> dict[str, Any] | None:
    """GET /api/v1/agent/voice/config — which voice provider is bound (ADR-082).

    Called per call BEFORE the realtime model is built (see
    voice_worker/main.py::entrypoint) — only that way does a runtime switch in MC
    take effect without a container restart. Fail-soft: returns None instead of
    raising, so that ``jarvis_core.voice_provider.resolve_voice_choice`` falls back
    to the env defaults and Jarvis stays able to speak even when the backend is down.
    Short timeout (3s) — a hanging call must not delay the session start.
    """
    try:
        resp = await _client.get("/api/v1/agent/voice/config", timeout=3.0)
        if resp.status_code != 200:
            logger.warning("voice_config fetch failed: HTTP %s", resp.status_code)
            return None
        return resp.json()
    except Exception as e:  # noqa: BLE001 — fail-soft, Jarvis darf nicht verstummen
        logger.warning("voice_config fetch failed: %s", e)
        return None


async def voice_credentials() -> dict[str, str] | None:
    """GET /api/v1/agent/voice/credentials — provider keys saved in the MC vault.

    Called per call right before the provider is chosen, so a key saved or
    replaced in the app works from the next call on, without a restart.
    Returns ``{env_name: value}`` (empty = nothing in the vault, use env), or
    None when the backend did not answer — the caller then keeps its env.
    Never logs the response body.
    """
    try:
        resp = await _client.get("/api/v1/agent/voice/credentials", timeout=3.0)
        if resp.status_code != 200:
            logger.warning("voice_credentials fetch failed: HTTP %s", resp.status_code)
            return None
        keys = (resp.json() or {}).get("keys") or {}
        return {str(k): str(v) for k, v in keys.items() if isinstance(v, str)}
    except Exception as e:  # noqa: BLE001 — fail-soft, Jarvis darf nicht verstummen
        logger.warning("voice_credentials fetch failed: %s", type(e).__name__)
        return None


async def report_voice_unsupported(provider: str, model: str | None, api: str) -> None:
    """POST /api/v1/agent/voice/unsupported-model — makes a silent
    failure loud (ADR-082 follow-up).

    Called when the bound runtime names an API (e.g. "live" — OpenAI's
    Live API, disjoint from Realtime) that THIS worker image cannot
    build. The caller itself falls back to its env defaults (Jarvis
    must never go silent) — this call only ensures that the drift becomes
    visible in MC's activity feed, instead of a wrong endpoint simply
    failing at connection setup.

    Fail-soft like every other call here: a failing report call must not
    additionally delay or block the fallback.
    """
    try:
        resp = await _client.post(
            "/api/v1/agent/voice/unsupported-model",
            json={"provider": provider, "model": model, "api": api},
            timeout=3.0,
        )
        if resp.status_code != 200:
            logger.warning("report_voice_unsupported failed: HTTP %s", resp.status_code)
    except Exception as e:  # noqa: BLE001 — fail-soft, darf den Fallback nicht blockieren
        logger.warning("report_voice_unsupported failed: %s", e)


async def vault_briefing() -> dict[str, Any]:
    """Fetch pre-session briefing JSON from MC backend.

    Calls GET /api/v1/agent/vault/briefing (requires vault:read scope).
    Returns the raw JSON shape:
      {current_iso, current_time_of_day_de, open_tasks, open_approvals_count,
       recent_lessons, recent_writes, agents_online, agents_offline,
       [error]}

    On HTTP failure the response is wrapped in {ok: False, error}.
    """
    resp = await _client.get("/api/v1/agent/vault/briefing")
    if resp.status_code != 200:
        return {"ok": False, "error": f"Briefing fetch failed ({resp.status_code})"}
    data = resp.json()
    data["ok"] = True
    return data


async def vault_write_note(
    content: str,
    type: str = "note",
    tags: list[str] | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """POST /api/v1/agent/vault/note (writes via inbox envelope).

    Requires vault:write scope on the voice agent token.
    idempotency_key omitted → backend generates a fresh one per call
    (each voice utterance = new note, no dedup needed).
    """
    if not title:
        first_line = (content.strip().split("\n", 1)[0] or "note")[:80]
        title = first_line

    payload: dict[str, Any] = {
        "title": title,
        "content": content,
        "type": type,
        "tags": tags or [],
    }
    resp = await _client.post("/api/v1/agent/vault/note", json=payload)
    resp.raise_for_status()
    return resp.json()


async def vault_search(
    query: str,
    agent: str | None = None,
    type: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """GET /api/v1/agent/vault/search (FTS5 full-text search).

    Requires vault:read scope on the voice agent token.
    limit is capped at 20 by the backend (Query(le=50), voice caps at 20).

    Smart-query behaviour (added 2026-05-18):
    1. The operator speaks sentences ("zeig mir das heutige Morgen-Briefing"). FTS5
       by default = AND of all tokens → "heutig" or "zeig" are in
       no note → 0 hits although "Morgen-Briefing" exists.
    2. We filter stop words via _smart_query and send the
       reduced keywords to the backend.
    3. If there are still 0 hits and the original query had ≥2 usable tokens:
       second attempt with the original query (sometimes the STT
       split proper names into "stop-word"-like words).
    """
    cleaned, or_fallback_useful = _smart_query(query)
    params: dict[str, Any] = {"q": cleaned, "limit": limit}
    if agent:
        params["agent"] = agent
    if type:
        params["type"] = type
    resp = await _client.get("/api/v1/agent/vault/search", params=params)
    resp.raise_for_status()
    data = resp.json()
    hits = data.get("hits") or []
    # If the smart query gave 0 hits AND we filtered → 2nd try
    # with the unmodified original (e.g. if the operator says a buzzword
    # that is in the stop-word filter).
    if not hits and or_fallback_useful and cleaned != query.strip():
        logger.info(
            "vault_search retry: smart-query %r→0 hits, retrying with original %r",
            cleaned, query,
        )
        params["q"] = query
        resp2 = await _client.get("/api/v1/agent/vault/search", params=params)
        if resp2.status_code == 200:
            data = resp2.json()
    return data


# Substrings the backend uses inside HTTPException details for the
# telegram-send pipeline. Ordered: first match wins. Keep the failure modes
# voice can actually explain to the operator in human-friendly German.
_TELEGRAM_REASON_MAP: tuple[tuple[str, str], ...] = (
    ("file too large", "file_too_large"),                  # backend telegram_reports too-large
    ("Reports-Bot nicht konfiguriert", "bot_unconfigured"),  # lang-de-ok
    ("Wrapper hat keinen attachment_path", "wrapper_no_attachment"),  # document/url kind  # lang-de-ok
    ("Vault-Wrapper nicht gefunden", "wrapper_not_found"),  # lang-de-ok
    ("attachment fehlt", "attachment_missing"),            # hardlink broken  # lang-de-ok
    ("attachment_path verlaesst", "attachment_unsafe"),    # path traversal blocked  # lang-de-ok
    ("Wrapper-Frontmatter ungueltig", "wrapper_invalid"),  # lang-de-ok
    ("schliessen sich aus", "input_mutex"),                # vault_path + deliverable_id  # lang-de-ok
    ("Telegram-Limit", "text_too_long"),  # lang-de-ok
    ("Telegram-Send fehlgeschlagen", "telegram_send_failed"),  # lang-de-ok
)


def _classify_telegram_error(detail: str | None) -> str:
    """Map a backend HTTPException detail string to a stable reason code.

    Jarvis narrates the reason; the code lets the function_tool in main.py
    pick a German sentence rather than reading the raw exception text aloud.
    Returns 'unknown_error' when no needle matches — Jarvis falls back to
    the literal detail in that case.
    """
    if not detail:
        return "unknown_error"
    haystack = detail.lower()
    for needle, code in _TELEGRAM_REASON_MAP:
        if needle.lower() in haystack:
            return code
    return "unknown_error"


async def vault_deliver_to_telegram(
    vault_path: str,
    caption: str | None = None,
) -> dict[str, Any]:
    """POST /api/v1/agent/me/telegram — ship a vault file to the operator.

    Used by Jarvis as concierge: when the operator says "schick mir den letzten
    Wetterbericht", Jarvis calls vault_search first → picks the top hit's
    path → invokes this helper with that path. Backend resolves the wrapper's
    attachment_path, validates it stays under the vault root, and forwards
    the binary via telegram_reports.send_document().

    Uses the consolidated /me/telegram endpoint (chat:write scope) with
    `vault_path` as the attachment source — one Telegram endpoint, three input
    modes (deliverable_id / document_deliverable_id / vault_path).

    Errors are translated to ``{ok: False, status, reason, error}`` instead
    of raising — Jarvis expects all tool outputs as data so it can narrate
    them. ``reason`` is a stable code (file_too_large, wrapper_not_found,
    etc.) the function_tool maps to a German sentence; ``error`` retains
    the raw backend detail for the unknown_error fallback path.

    Note: /me/telegram requires non-empty ``text`` — we pass caption (or a
    placeholder) as text since text becomes the document caption.
    """
    body: dict[str, Any] = {
        "text": caption or "Here is the file.",
        "vault_path": vault_path,
    }
    resp = await _client.post("/api/v1/agent/me/telegram", json=body)
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail")
        except Exception:
            detail = resp.text
        return {
            "ok": False,
            "status": resp.status_code,
            "reason": _classify_telegram_error(detail),
            "error": str(detail) if detail else "telegram delivery failed",
        }
    data = resp.json()
    # /me/telegram returns {ok, message_id}; preserve the legacy
    # `telegram_message_id` alias the voice main.py + tests expect.
    if data.get("ok") and "message_id" in data and "telegram_message_id" not in data:
        data["telegram_message_id"] = data["message_id"]
    return data


async def voice_display(
    kind: str,
    data: dict[str, Any],
    title: str | None = None,
) -> dict[str, Any]:
    """POST /api/v1/voice/display — push a card to the operator's VoiceDrawer.

    `kind` is one of memory|url|file|task. `data` carries kind-specific
    fields the frontend Card renders (e.g. for memory: vault_path, snippet,
    type, agent; for url: url, domain, favicon). `title` is optional;
    frontend falls back to a kind-specific default.

    Used by Jarvis function-tools (show_memory/url/file/task). Fail-soft:
    backend wraps Redis failures as 200 + ok=False, the function-tool
    surfaces that to xAI which then narrates a fallback.
    """
    body: dict[str, Any] = {"kind": kind, "data": data}
    if title:
        body["title"] = title
    resp = await _client.post("/api/v1/voice/display", json=body)
    resp.raise_for_status()
    return resp.json()


async def get_task(task_id: str) -> dict[str, Any]:
    """GET /api/v1/agent/boards/{board}/tasks/{id} — fetch one task.

    Used by show_task to populate the TaskCard with current status +
    assignee instead of guessing from voice-stale memory.
    """
    resp = await _client.get(
        f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/tasks/{task_id}"
    )
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code}
    return resp.json()


async def get_deliverables(
    task_id: str, include_content: bool = False
) -> dict[str, Any]:
    """GET /api/v1/agent/boards/{board}/tasks/{id}/deliverables.

    Deliverables are the actual work result of a task (Markdown
    documents, files, reports). ``include_content=True`` also returns the
    full text — only request it when it is needed, otherwise the
    response gets large.

    The endpoint responds with a bare list; the ``deliverables`` key
    is still accepted defensively here in case the shape changes.
    """
    resp = await _client.get(
        f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/tasks/{task_id}/deliverables",
        params={"include_content": str(bool(include_content)).lower()},
    )
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code}
    data = resp.json()
    items = data if isinstance(data, list) else (data.get("deliverables") or [])
    return {"ok": True, "deliverables": items}


async def get_task_events(task_id: str, limit: int = 10) -> dict[str, Any]:
    """GET /api/v1/agent/boards/{board}/tasks/{id}/events — status history.

    Verified 25.07. (agent_task_status.py): the endpoint responds with a
    bare list of ``TaskEvent`` dumps, each with ``from_status``,
    ``to_status``, ``changed_by``, ``reason``, ``created_at`` — newest first.
    The ``events`` key is still accepted defensively.
    """
    resp = await _client.get(
        f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/tasks/{task_id}/events",
        params={"limit": max(1, min(int(limit or 10), 100))},
    )
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code}
    data = resp.json()
    items = data if isinstance(data, list) else (data.get("events") or [])
    return {"ok": True, "events": items}


async def get_task_checklist(task_id: str) -> dict[str, Any]:
    """GET /api/v1/agent/boards/{board}/tasks/{id}/checklist — progress.

    Verified 25.07. (agent_scoped.py): bare list of
    ``TaskChecklistItem`` with ``title`` and ``status``
    (pending|in_progress|done|blocked|skipped), sorted by ``sort_order``.
    """
    resp = await _client.get(
        f"/api/v1/agent/boards/{JARVIS_BOARD_ID}/tasks/{task_id}/checklist"
    )
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code}
    data = resp.json()
    items = data if isinstance(data, list) else (data.get("items") or [])
    return {"ok": True, "items": items}


async def voice_graph_highlight(filter: dict[str, Any]) -> dict[str, Any]:
    """POST /api/v1/voice/graph-highlight — broadcasts filter command to frontend.

    Requires vault:read scope on the voice agent token. Backend validates the
    filter shape (whitelisted keys, str|list[str] values) and publishes to the
    `voice:graph-highlight` Redis channel. The frontend WS subscriber forwards
    the payload to the 3D graph (M.4 T9, frontend wiring).

    Returns the backend response verbatim:
      {"ok": True, "published_at": "<iso8601>"}
    or on Redis failure (fail-soft, HTTP 200):
      {"ok": False, "error": "<msg>", "published_at": None}
    """
    resp = await _client.post(
        "/api/v1/voice/graph-highlight",
        json={"filter": filter},
    )
    resp.raise_for_status()
    return resp.json()


async def query_memory(query: str, limit: int = 5) -> dict[str, Any]:
    """Searches the knowledge base for relevant entries.

    Bug A fix (2026-05-14): the endpoint is /api/v1/agent/knowledge (NOT
    /api/v1/agent/boards/{id}/knowledge — the latter returns 404). The endpoint
    itself filters by agent.board_id + agent.id + global entries
    (see agent_scoped.py:agent_list_knowledge).

    Smart query (2026-05-18): stop words removed before the query goes to the
    backend — Knowledge.search is `LIKE %q%`, so not very
    tolerant of "heutiges morgen briefing"-style phrases.
    On 0 hits, fall back to the original query.
    """
    cleaned, or_fallback_useful = _smart_query(query)
    resp = await _client.get(
        "/api/v1/agent/knowledge",
        params={"search": cleaned, "limit": limit},
    )
    if resp.status_code != 200:
        return {"ok": False, "error": f"Knowledge query failed ({resp.status_code})"}
    entries = resp.json()
    # Fallback: if the smart filter gave 0 hits and there was something to filter,
    # try again with the original string. It is cheap (in-memory LIKE).
    if not entries and or_fallback_useful and cleaned != query.strip():
        logger.info(
            "query_memory retry: smart-query %r→0 hits, retrying with original %r",
            cleaned, query,
        )
        resp2 = await _client.get(
            "/api/v1/agent/knowledge",
            params={"search": query, "limit": limit},
        )
        if resp2.status_code == 200:
            entries = resp2.json()
    return {
        "ok": True,
        "count": len(entries),
        "entries": [
            {
                "title": e.get("title") or (e.get("content") or "")[:80],
                "type": e.get("memory_type"),
                "snippet": (e.get("content") or "")[:200],
            }
            for e in entries[:limit]
        ],
    }
