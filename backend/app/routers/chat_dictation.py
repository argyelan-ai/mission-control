"""``POST /api/v1/chat/dictation`` — the composer's microphone.

A recording goes in, text comes out, for the message field. The text is
never sent by this route and never stored: the recording lives in memory for
the length of the call. If transcription fails the answer says why and the
device keeps its recording for another try.

Login needed (``require_user``: an agent token cannot call it). Each call
names the provider the device's owner chose in Settings (``provider``; empty:
the ``dictation_provider`` setting) — see ``services/dictation`` — and asks
that one and nothing else. A provider that streams from the browser (``live``)
gets its connection through ``POST .../live-token``: a single-use token, never
the provider's key.
"""
from __future__ import annotations

import logging
import re
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field, field_validator

from app.auth import require_user
from app.config import settings
from app.services import dictation
from app.services.dictation import cleanup
from app.services.dictation.local import ending_for

logger = logging.getLogger("mc.dictation")

router = APIRouter(prefix="/api/v1/chat/dictation", tags=["chat-dictation"])

_LANGUAGE = re.compile(r"^[a-z]{2,3}$")
_PROVIDER = Query(None, max_length=40, description="The recogniser chosen in Settings; empty: the install's default.")

#: Single-use tokens per person in the last minute (in memory: one backend
#: process serves the chat; a restart only forgets a minute of counting).
_token_limit: dict[str, deque[float]] = defaultdict(deque)
_WINDOW_S = 60.0


def _count_token(user_id: str) -> bool:
    """True when this person may have one more token now."""
    now = time.monotonic()
    seen = _token_limit[user_id]
    while seen and now - seen[0] >= _WINDOW_S:
        seen.popleft()
    if len(seen) >= max(0, settings.dictation_live_tokens_per_minute):
        return False
    seen.append(now)
    return True


def _no(status: int, reason: str) -> HTTPException:
    return HTTPException(status, detail={"reason": reason})


@router.get("/providers")
async def providers(_user=Depends(require_user)) -> dict:
    """The recognisers Settings offers, where each runs (``home`` / ``cloud``)
    and whether it gives live text. Nothing is probed or paid for."""
    return {"default": (settings.dictation_provider or "").strip(), "providers": dictation.catalog()}


@router.get("/status")
async def status(provider: str | None = _PROVIDER, _user=Depends(require_user)) -> dict:
    """Is dictation with this recogniser available right now? The microphone
    asks once before it records, so a service that is off shows as off
    instead of failing after the speaking. ``max_seconds`` is the limit the
    route enforces: the device stops and writes there instead of guessing a
    number. A cloud recogniser is never called here (a call may cost money):
    it is available when its key is stored."""
    limit = settings.dictation_max_seconds
    try:
        chosen = dictation.get(provider)
    except dictation.DictationError as exc:
        name = (provider or settings.dictation_provider or "").strip()
        return {"available": False, "provider": name, "max_seconds": limit, "reason": exc.reason}
    out = {"available": await chosen.available(), "provider": chosen.name, "max_seconds": limit, "live": bool(chosen.live), "where": chosen.where}
    if not out["available"] and hasattr(chosen, "unavailable_reason"):
        reason = await chosen.unavailable_reason()
        if reason:
            out["reason"] = reason
    return out


@router.post("/live-token")
async def live_token(provider: str | None = _PROVIDER, user=Depends(require_user)) -> dict:
    """A single-use token for the browser to stream to a live recogniser. The
    provider's key stays here; the token lives a few minutes and opens one
    session, which the provider closes at ``dictation_max_seconds``."""
    try:
        chosen = dictation.get(provider)
    except dictation.DictationError as exc:
        raise _no(exc.status, exc.reason) from None
    if not chosen.live:
        raise _no(409, "not_live")
    if not _count_token(str(user.id)):
        raise _no(429, "too_many")
    limit = settings.dictation_max_seconds
    try:
        got = await chosen.live_token(max_seconds=limit)  # type: ignore[attr-defined]
    except dictation.DictationError as exc:
        raise _no(exc.status, exc.reason) from None
    return {"provider": chosen.name, **got, "max_seconds": limit}


@router.post("")
async def transcribe(
    file: UploadFile = File(...),
    duration_ms: int | None = Query(None, ge=0, description="Length the device measured."),
    language: str | None = Query(None),
    provider: str | None = _PROVIDER,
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
        chosen = dictation.get(provider)
        text = await chosen.transcribe(audio, filename=f"dictation.{ending}", language=language)
    except dictation.DictationError as exc:
        raise _no(exc.status, exc.reason) from None

    if not text:
        return {"text": "", "provider": chosen.name, "empty": True}
    return {"text": text, "provider": chosen.name}


class CleanupRequest(BaseModel):
    # Far above what is ever smoothed (longer texts keep their raw form): only a
    # ceiling for what is read into memory.
    text: str = Field(max_length=100_000)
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
