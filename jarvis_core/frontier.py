"""Frontier delegation for Jarvis (ADR-062).

Jarvis is a concierge, not a thinker — the realtime/text models are tuned for
fast conversation, not for heavy analysis, planning or knowledge questions.
For such questions Jarvis delegates via ``ask_frontier`` to a strong OpenAI
text model and relays its answer in its own words.

Deliberately uses ``httpx`` directly against the OpenAI chat-completions API —
exactly like ``jarvis_core.brain`` (ADR-061). No new SDK, no lock regeneration;
in tests a mocked HTTP client is injected, there are never real API calls.

Model choice (env ``JARVIS_FRONTIER_MODEL``, otherwise ``DEFAULT_FRONTIER_MODEL``):
The following list is a **snapshot from 2026-07-10, not a contract** — the
model offering changes, ``JARVIS_FRONTIER_MODEL`` overrides at any time.
On 2026-07-10 ``GET /v1/models`` with the operator key returned, among others,
these text/reasoning models (excerpt, descending by capability):

    gpt-5.6-luna / gpt-5.6-sol / gpt-5.6-terra   (5.6 code names, ambiguous)
    gpt-5.5-pro / gpt-5.5                         (5.5 flagship)
    gpt-5.4-pro / gpt-5.4 · gpt-5.2-pro · gpt-5-pro · gpt-5
    gpt-4.1 · gpt-4o · o3 · o1 · o4-mini          (older generations)

Default = ``gpt-5.5``: the newest clearly named, generally available
flagship. Deliberately NOT the ``-pro`` tier (very high reasoning latency, tends
to blow the 120s budget of a concierge answer) and NOT the 5.6 code names
(luna/sol/terra are of unclear specialisation, no documented general flagship).
The operator can override via ``JARVIS_FRONTIER_MODEL`` at any time.

Fallback chain: configured/default model → on a call error, once
``FALLBACK_FRONTIER_MODEL`` (gpt-4o, practically always exists) → otherwise an
honest error to the caller.
"""

from __future__ import annotations

import asyncio
import logging
import os

import httpx

logger = logging.getLogger("jarvis_core.frontier")

OPENAI_BASE_URL = "https://api.openai.com/v1"

# Hard overall cap for the ask_frontier TOOL call (incl. fallback). The
# concierge must not hang for minutes; if it runs longer, abort honestly.
ASK_FRONTIER_HARD_CAP_SECONDS = 90.0
# Token cap (cost/latency). ``max_completion_tokens`` is the current param
# (reasoning models like gpt-5.x reject ``max_tokens``; gpt-4o accepts both).
ASK_FRONTIER_MAX_TOKENS = 800
BRIEFING_MAX_TOKENS = 500

# See module docstring: /v1/models finding from 2026-07-10.
DEFAULT_FRONTIER_MODEL = "gpt-5.5"
# Last fallback tier when the configured model raises an error
# (e.g. model name withdrawn, quota, transient 5xx).
FALLBACK_FRONTIER_MODEL = "gpt-4o"

# Generous: heavy analysis/planning answers may take a while. The
# concierge announces it beforehand ("one moment, let me think").
DEFAULT_TIMEOUT_SECONDS = 120.0


_TRUTHY = frozenset({"1", "true", "yes", "on"})


def is_tool_enabled() -> bool:
    """Whether the ``ask_frontier`` TOOL is offered (Env ``JARVIS_FRONTIER_ENABLED``).

    Default **false** (ADR-062): every ask_frontier call costs money per request, hence
    opt-in. Only the interactive tool is gated — the daily briefing job (C3)
    has its own gate ``JARVIS_BRIEFING_ENABLED``, a max_tokens cap and
    runs once a day; it is NOT affected by this gate.
    """
    return (os.environ.get("JARVIS_FRONTIER_ENABLED") or "").strip().lower() in _TRUTHY


def resolve_model(explicit: str | None = None) -> str:
    """Determines the frontier model: explicit arg → env → default."""
    return explicit or os.environ.get("JARVIS_FRONTIER_MODEL") or DEFAULT_FRONTIER_MODEL


def _should_fallback(exc: Exception) -> bool:
    """Fallback only for transient/recoverable errors of the primary model.

    YES: timeout, 5xx (server), 404/400 referring to the model (model withdrawn).
    NO: 401/403 (auth) and other 4xx (bad request) — a different model will not
    fix that, so pass it through honestly instead of paying for a second failed attempt.
    """
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status >= 500:
            return True
        if status == 404:
            return True
        if status == 400:
            body = ""
            try:
                body = exc.response.text.lower()
            except Exception:  # noqa: BLE001
                body = ""
            return "model" in body
        return False  # 401/403/429/other 4xx → no fallback
    # Unknown/transport error → allow one fallback attempt.
    return isinstance(exc, httpx.HTTPError)


async def complete_text(
    *,
    system: str,
    user: str,
    api_key: str | None = None,
    model: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    base_url: str = OPENAI_BASE_URL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    fallback_model: str | None = FALLBACK_FRONTIER_MODEL,
    max_tokens: int | None = None,
) -> str:
    """A single chat-completions call without tools → plain text.

    Shared between the ``ask_frontier`` tool (Jarvis) and the morning-briefing job
    (ADR-062). Raises on final failure (the fallback fails too) —
    the caller catches and reports honestly.

    The fallback chain applies ONLY to transient/recoverable errors of the primary
    model (timeout, 5xx, model-not-found — see ``_should_fallback``), not to
    401/403/bad-request and not to an empty-but-successful answer.
    """
    key = api_key or os.environ.get("OPENAI_API_KEY") or ""
    if not key:
        raise RuntimeError("OPENAI_API_KEY missing — frontier delegation not possible.")

    primary = resolve_model(model)
    own_http = http_client is None
    http = http_client or httpx.AsyncClient(timeout=timeout)

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    async def _call(model_name: str) -> str:
        body: dict = {"model": model_name, "messages": messages}
        if max_tokens is not None:
            # max_completion_tokens: current param that reasoning models
            # (gpt-5.x) also accept; max_tokens would throw a 400 there.
            body["max_completion_tokens"] = max_tokens
        resp = await http.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()
        return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""

    try:
        try:
            text = await _call(primary)
        except Exception as e:  # noqa: BLE001 — decide whether a fallback can help
            if fallback_model and fallback_model != primary and _should_fallback(e):
                logger.warning(
                    "Frontier model %r failed (%s) — falling back to %r",
                    primary, e, fallback_model,
                )
                text = await _call(fallback_model)
            else:
                raise
        return text.strip()
    finally:
        if own_http:
            await http.aclose()


async def ask_frontier(
    question: str,
    context_hint: str | None = None,
    *,
    api_key: str | None = None,
    model: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    base_url: str = OPENAI_BASE_URL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """Delegates a hard question to the frontier model → structured answer.

    Returns ``{"ok": True, "answer": "...", "model": "..."}`` or, on error,
    ``{"ok": False, "error": "..."}`` — Jarvis narrates both (the answer in
    its own words, the error as an honest short message).
    """
    system = (
        "Du bist ein praeziser, analytischer Assistent, der einem Sprach-Concierge "
        "namens Jarvis zuarbeitet. Beantworte die Frage gruendlich, aber kompakt und "
        "strukturiert. Jarvis liest deine Antwort dem Operator vor bzw. gibt sie in "
        "eigenen Worten wieder — schreibe daher klar, ohne Fuellwoerter, ohne "
        "Meta-Kommentar ueber dich selbst. Deutsch, es sei denn die Frage ist englisch."
    )
    user = question if not context_hint else f"Kontext: {context_hint}\n\nFrage: {question}"
    try:
        # Hard overall cap over the whole tool call (incl. fallback): the
        # concierge must not hang silently for minutes.
        answer = await asyncio.wait_for(
            complete_text(
                system=system,
                user=user,
                api_key=api_key,
                model=model,
                http_client=http_client,
                base_url=base_url,
                timeout=timeout,
                max_tokens=ASK_FRONTIER_MAX_TOKENS,
            ),
            timeout=ASK_FRONTIER_HARD_CAP_SECONDS,
        )
        if not answer:
            return {"ok": False, "error": "The frontier model returned without an answer."}
        return {"ok": True, "answer": answer, "model": resolve_model(model)}
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("ask_frontier hit hard cap %.0fs", ASK_FRONTIER_HARD_CAP_SECONDS)
        return {
            "ok": False,
            "reason": "timeout",
            "message": "Die Analyse dauert zu lange, ich breche ab.",
            "error": f"ask_frontier exceeded {ASK_FRONTIER_HARD_CAP_SECONDS:.0f}s",
        }
    except Exception as e:  # noqa: BLE001 — surface as data, Jarvis narrates
        logger.exception("ask_frontier failed")
        return {"ok": False, "error": str(e)}
