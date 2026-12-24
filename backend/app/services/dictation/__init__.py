"""Dictation: one interface, providers as entries in a register.

The composer's microphone sends a recording; a provider turns it into text.
Which provider answers is one setting (``dictation_provider``), never a
guess made at call time:

* a provider is an entry in ``_PROVIDERS`` — a further one (a cloud service
  the operator switches on) is one more ``register()`` call, not a branch in
  the route;
* a name that is not registered is **refused**, it is never replaced by
  another provider. There is no fall-back chain in this package, by design:
  the operator's voice leaves the machine only when the operator has chosen a
  provider that sends it away.

The shared chain of channel voice notes (``voice_transcription``) is a
different thing and is not used here (ADR-120).
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from app.config import settings


class DictationError(Exception):
    """A "no" with a reason the client can read (``reason`` is a stable code)."""

    status = 500

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Unavailable(DictationError):
    """The provider cannot be reached, or is not set up. Nothing was lost:
    the recording is still on the device."""

    status = 503


class Failed(DictationError):
    """The provider was reached and could not transcribe."""

    status = 502


class Unreadable(DictationError):
    """The recording is empty or cannot be decoded."""

    status = 422


class TooLong(DictationError):
    status = 413


class SpeechToText(Protocol):
    name: str

    async def transcribe(
        self, audio: bytes, *, filename: str, language: str | None = None
    ) -> str: ...

    async def available(self) -> bool: ...


_PROVIDERS: dict[str, Callable[[], SpeechToText]] = {}


def register(name: str, factory: Callable[[], SpeechToText]) -> None:
    _PROVIDERS[name] = factory


def registered() -> list[str]:
    return sorted(_PROVIDERS)


def current() -> SpeechToText:
    """The chosen provider — or a refusal. Never another one."""
    name = (settings.dictation_provider or "").strip()
    factory = _PROVIDERS.get(name)
    if factory is None:
        raise Unavailable("provider_unknown")
    return factory()


from app.services.dictation import local as _local  # noqa: E402

register("local", _local.LocalSpeechToText)
