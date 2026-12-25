"""The local speech service (``scripts/stt-server``): OpenAI-shaped, on the
operator's own machine.

This module talks to ONE address, ``settings.stt_base_url``, and to nothing
else. It has no key, sends no key and knows no other provider — so a service
that is off is "off", never a reason to try somewhere else.
"""
from __future__ import annotations

import logging

import httpx

from app.config import settings
from app.services.dictation import Failed, TooLong, Unavailable, Unreadable

logger = logging.getLogger("mc.dictation")

# The service converts by file ending (ffmpeg on its host), so the ending is
# set from the content type the browser reports: an iPhone sends mp4/aac,
# other browsers webm/opus.
_ENDINGS = {
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "aac",
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
}
_CONNECT_S = 3.0
_READ_S = 60.0


def ending_for(content_type: str | None) -> str | None:
    base = (content_type or "").split(";")[0].strip().lower()
    return _ENDINGS.get(base)


def _transport() -> httpx.AsyncBaseTransport | None:
    """Tests replace this; production uses the default transport."""
    return None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=_transport(),
        timeout=httpx.Timeout(_READ_S, connect=_CONNECT_S),
        follow_redirects=False,
    )


def _base() -> str:
    base = (settings.stt_base_url or "").strip().rstrip("/")
    if not base:
        raise Unavailable("service_off")
    return base


class LocalSpeechToText:
    name = "local"
    where = "home"
    live = False

    async def transcribe(
        self, audio: bytes, *, filename: str, language: str | None = None
    ) -> str:
        url = f"{_base()}/audio/transcriptions"
        data = {"model": (settings.stt_model or "").strip()}
        if language:
            data["language"] = language
        try:
            async with _client() as http:
                r = await http.post(url, data=data, files={"file": (filename, audio)})
        except httpx.ReadTimeout as exc:
            logger.warning("local speech service took longer than %.0f s", _READ_S)
            raise Unavailable("service_slow") from exc
        except httpx.HTTPError as exc:  # also when it goes away in the middle of the upload
            logger.warning("local speech service unreachable: %s", type(exc).__name__)
            raise Unavailable("service_off") from exc
        if r.status_code == 400:
            raise Unreadable("unreadable")
        if r.status_code == 413:
            raise TooLong("too_long")
        if r.status_code >= 400:
            logger.warning("local speech service answered %s", r.status_code)
            raise Failed("transcription_failed")
        try:
            answer = r.json()
        except ValueError as exc:
            raise Failed("transcription_failed") from exc
        text = answer.get("text") if isinstance(answer, dict) else None
        if not isinstance(text, str):
            raise Failed("transcription_failed")
        return text.strip()

    async def available(self) -> bool:
        try:
            base = _base()
        except Unavailable:
            return False
        root = base[: -len("/v1")] if base.endswith("/v1") else base
        try:
            async with _client() as http:
                r = await http.get(f"{root}/health", timeout=httpx.Timeout(2.0))
        except httpx.HTTPError:
            return False
        return r.status_code == 200
