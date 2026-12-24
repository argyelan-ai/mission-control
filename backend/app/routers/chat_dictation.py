"""``POST /api/v1/chat/dictation`` — the composer's microphone.

A recording goes in, text comes out, for the message field. The text is
never sent by this route and never stored: the recording lives in memory for
the length of the call. If transcription fails the answer says why and the
device keeps its recording for another try.

Login needed (``require_user``: an agent token cannot call it). The route asks
the provider named by the ``dictation_provider`` setting — see
``services/dictation`` — and nothing else.
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, field_validator

from app.auth import require_user
from app.config import settings
from app.services import dictation
from app.services.dictation import cleanup
from app.services.dictation.local import ending_for

logger = logging.getLogger("mc.dictation")

router = APIRouter(prefix="/api/v1/chat/dictation", tags=["chat-dictation"])

_LANGUAGE = re.compile(r"^[a-z]{2,3}$")


def _no(status: int, reason: str) -> HTTPException:
    return HTTPException(status, detail={"reason": reason})


@router.get("/status")
async def status(_user=Depends(require_user)) -> dict:
    """Is dictation available right now? The microphone asks once before it
    records, so a service that is off shows as off instead of failing after
    the speaking. ``max_seconds`` is the limit the route enforces: the device
    stops and writes there instead of guessing a number."""
    limit = settings.dictation_max_seconds
    try:
        provider = dictation.current()
    except dictation.DictationError:
        return {"available": False, "provider": (settings.dictation_provider or ""), "max_seconds": limit}
    return {"available": await provider.available(), "provider": provider.name, "max_seconds": limit}


@router.post("")
async def transcribe(
    file: UploadFile = File(...),
    duration_ms: int | None = Query(None, ge=0, description="Length the device measured."),
    language: str | None = Query(None),
    _user=Depends(require_user),
) -> dict:
    ending = ending_for(file.content_type)
    if ending is None:
        raise _no(415, "unsupported_type")
    if duration_ms is not None and duration_ms > settings.dictation_max_seconds * 1000:
        raise _no(413, "too_long")
    if language is not None and not _LANGUAGE.match(language):
        raise _no(422, "bad_language")

    limit = settings.dictation_max_bytes
    audio = await file.read(limit + 1)
    if len(audio) > limit:
        raise _no(413, "too_large")
    if not audio:
        raise _no(422, "unreadable")

    try:
        provider = dictation.current()
        text = await provider.transcribe(audio, filename=f"dictation.{ending}", language=language)
    except dictation.DictationError as exc:
        raise _no(exc.status, exc.reason) from exc

    if not text:
        return {"text": "", "provider": provider.name, "empty": True}
    return {"text": text, "provider": provider.name}


class CleanupRequest(BaseModel):
    text: str
    language: str | None = None

    @field_validator("text")
    @classmethod
    def _not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty")
        return value


@router.post("/cleanup")
async def smooth(body: CleanupRequest, _user=Depends(require_user)) -> dict:
    """Smooths a dictated text with the local model. Always answers with the
    text to use: the smoothed one, or the raw one with the reason it was kept
    (``disabled``, ``too_slow``, ``model_unavailable``, ``guard`` …). The text
    is never stored and never leaves the machine."""
    outcome = await cleanup.clean(body.text, body.language)
    return {"text": outcome.text, "status": outcome.status, "reason": outcome.reason}
