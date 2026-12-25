"""ElevenLabs as a dictation provider (cloud). Used only when a person chose it
in Settings; nothing falls back to it and it falls back to nothing.

Live text: the browser streams the microphone to ElevenLabs' realtime socket
itself. It connects with a single-use token this module asks for; the key
(secret ``elevenlabs_api_key``) never leaves the backend — it is not returned,
not logged and not part of any error text (only exception type names and
HTTP status codes are logged).

A whole recording (after a lost connection) goes through ``transcribe``: the
backend sends it to the batch endpoint with the same key.

Protocol facts and where they come from (read 2026-12-24):

* token: ``POST {base}/v1/single-use-token/realtime_scribe`` with header
  ``xi-api-key``; answer ``{"token": "..."}``, valid 15 minutes, consumed on
  use; ``max_session_duration_seconds`` closes the realtime session after that
  long — https://elevenlabs.io/docs/api-reference/tokens/create
* realtime socket ``wss://api.elevenlabs.io/v1/speech-to-text/realtime``,
  token in the ``token`` query parameter, models ``scribe_v2_realtime`` and
  ``scribe_v3_live`` —
  https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime
* batch: ``POST {base}/v1/speech-to-text``, multipart ``model_id`` (``scribe_v3``),
  ``file``, ``language_code``; answer field ``text`` —
  https://elevenlabs.io/docs/api-reference/speech-to-text/convert and
  https://elevenlabs.io/docs/overview/models
* errors by HTTP status: 401 authentication, 402 payment required, 403
  authorization, 429 rate limit, 5xx server —
  https://elevenlabs.io/docs/eleven-api/resources/errors
"""
from __future__ import annotations

import logging

import httpx

from app.config import settings
from app.services.dictation import Busy, Exhausted, Failed, Unavailable

logger = logging.getLogger("mc.dictation")

SECRET_KEY = "elevenlabs_api_key"
LIVE_MODEL = "scribe_v3_live"
BATCH_MODEL = "scribe_v3"
#: The documented life of a single-use token.
TOKEN_LIFE_S = 900
_CONNECT_S = 5.0
_READ_S = 60.0


def _transport() -> httpx.AsyncBaseTransport | None:
    """Tests replace this; production uses the default transport."""
    return None


def _client() -> httpx.AsyncClient:
    # Never follow a redirect: the key travels in a header.
    return httpx.AsyncClient(
        transport=_transport(),
        timeout=httpx.Timeout(_READ_S, connect=_CONNECT_S),
        follow_redirects=False,
    )


async def _api_key() -> str | None:
    """The key from the secrets table, or ``None``. Never raises."""
    try:
        from app.database import async_session_maker
        from app.services import secrets_helper

        async with async_session_maker() as session:
            return await secrets_helper.get_secret_plaintext_by_key(session, SECRET_KEY)
    except Exception as exc:  # noqa: BLE001 — a vault hiccup is "no key", said plainly
        logger.warning("elevenlabs key not readable: %s", type(exc).__name__)
        return None


async def _key_or_refuse() -> str:
    key = (await _api_key() or "").strip()
    if not key:
        raise Unavailable("key_missing")
    return key


def _base() -> str:
    return (settings.elevenlabs_api_base or "").strip().rstrip("/")


def _refusal(status: int, what: str) -> Exception:
    """A plain reason for an HTTP answer that is not a success. The body is
    never read into a message: it may repeat what was sent."""
    logger.warning("elevenlabs %s answered %s", what, status)
    if status in (401, 403):
        return Failed("key_refused")
    if status == 402:
        return Exhausted("quota_used_up")
    if status == 429:
        return Busy("service_busy")
    if status >= 500:
        return Unavailable("service_unreachable")
    return Failed("service_failed")


async def _post(what: str, url: str, **kw) -> httpx.Response:
    key = await _key_or_refuse()
    try:
        async with _client() as http:
            r = await http.post(url, headers={"xi-api-key": key}, **kw)
    except httpx.HTTPError as exc:
        logger.warning("elevenlabs %s unreachable: %s", what, type(exc).__name__)
        raise Unavailable("service_unreachable") from None
    if r.status_code != 200:
        raise _refusal(r.status_code, what)
    return r


def _field(r: httpx.Response, name: str) -> str:
    try:
        answer = r.json()
    except ValueError:
        raise Failed("service_failed") from None
    value = answer.get(name) if isinstance(answer, dict) else None
    if not isinstance(value, str):
        raise Failed("service_failed")
    return value


class ElevenLabsSpeechToText:
    name = "elevenlabs"
    where = "cloud"
    live = True

    async def live_token(self, *, max_seconds: int) -> dict:
        r = await _post(
            "token",
            f"{_base()}/v1/single-use-token/realtime_scribe",
            params={"max_session_duration_seconds": int(max_seconds)},
        )
        token = _field(r, "token")
        if not token:
            raise Failed("service_failed")
        return {
            "token": token,
            "url": settings.elevenlabs_realtime_url,
            "model_id": LIVE_MODEL,
            "expires_in_s": TOKEN_LIFE_S,
        }

    async def transcribe(self, audio: bytes, *, filename: str, language: str | None = None) -> str:
        data = {"model_id": BATCH_MODEL}
        if language:
            data["language_code"] = language
        r = await _post("transcription", f"{_base()}/v1/speech-to-text", data=data, files={"file": (filename, audio)})
        return _field(r, "text").strip()

    async def unavailable_reason(self) -> str | None:
        return None if (await _api_key() or "").strip() else "key_missing"

    async def available(self) -> bool:
        """Whether a key is stored. Asks ElevenLabs nothing: every call there
        may cost money."""
        return await self.unavailable_reason() is None

