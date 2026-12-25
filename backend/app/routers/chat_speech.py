"""``POST /api/v1/chat/speech``: read an answer aloud.

The text of an answer goes in, audio (a wav file) comes out. The text is
cleaned here first (``services/speech/clean``): code blocks, tables, links and
markup are never read. Nothing is stored: the text and the audio live in
memory for the length of the call. When it fails, the answer says why with a
stable reason and the button shows it; no other voice is tried.

Login needed (``require_user``: an agent token cannot call it). The route asks
the provider named by the ``speech_provider`` setting, see ``services/speech``,
and nothing else.
"""
from __future__ import annotations

import asyncio
import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, field_validator

from app.auth import require_user
from app.config import settings
from app.services import speech
from app.services.speech.clean import clean_for_speech

logger = logging.getLogger("mc.speech")

router = APIRouter(prefix="/api/v1/chat/speech", tags=["chat-speech"])

_LANGUAGE = re.compile(r"^[a-z]{2,3}$")


def _no(status: int, reason: str) -> HTTPException:
    return HTTPException(status, detail={"reason": reason})


@router.get("/status")
async def status(_user=Depends(require_user)) -> dict:
    """Is reading aloud available right now? ``max_chars`` is the longest text
    that is spoken, so a client can say so before it asks."""
    limit = settings.speech_max_chars
    try:
        provider = speech.current()
    except speech.SpeechError:
        return {"available": False, "provider": (settings.speech_provider or ""), "max_chars": limit}
    return {"available": await provider.available(), "provider": provider.name, "max_chars": limit}


class SpeechRequest(BaseModel):
    text: str
    # The language of the page: it decides the words said for code, tables and
    # links, and which spelling list applies. `None` = German.
    language: str | None = None

    @field_validator("text")
    @classmethod
    def _not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty")
        return value

    @field_validator("language")
    @classmethod
    def _language(cls, value: str | None) -> str | None:
        if value is not None and not _LANGUAGE.match(value):
            raise ValueError("bad_language")
        return value


@router.post("")
async def read_aloud(body: SpeechRequest, _user=Depends(require_user)) -> Response:
    # The source has a bound too, before any work is done on it.
    if len(body.text) > settings.speech_max_input_chars:
        raise _no(413, "too_long")
    # Up to 60,000 characters of patterns: never on the event loop.
    spoken = await asyncio.to_thread(clean_for_speech, body.text, body.language)
    if not spoken:
        raise _no(422, "nothing_to_say")
    if len(spoken) > settings.speech_max_chars:
        raise _no(413, "too_long")
    try:
        audio = await speech.current().speak(spoken)
    except speech.SpeechError as exc:
        raise _no(exc.status, exc.reason) from exc
    return Response(content=audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})
