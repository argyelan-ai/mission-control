"""Reading aloud: one interface, providers as entries in a register.

The chat's speaker button sends the text of an answer; a provider turns it
into audio. Which provider answers is one setting (``speech_provider``), never
a guess made at call time:

* a provider is an entry in ``_PROVIDERS``: a further one (a cloud voice the
  operator switches on) is one more ``register()`` call, not a branch in the
  route;
* a name that is not registered is **refused**, never replaced by another
  provider. There is no fall-back chain in this package, by design: the text
  of an answer leaves the machine only when the operator has chosen a
  provider that sends it away (ADR-120).
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from app.config import settings


class SpeechError(Exception):
    """A "no" with a reason the client can read (``reason`` is a stable code)."""

    status = 500

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Unavailable(SpeechError):
    """The provider cannot be reached or is not set up. Nothing was lost."""

    status = 503


class Failed(SpeechError):
    """The provider was reached and could not speak."""

    status = 502


class TooLong(SpeechError):
    status = 413


class NothingToSay(SpeechError):
    status = 422


class TextToSpeech(Protocol):
    name: str

    async def speak(self, text: str) -> bytes:
        """Audio (a wav file) for ``text``."""
        ...

    async def available(self) -> bool: ...


_PROVIDERS: dict[str, Callable[[], TextToSpeech]] = {}


def register(name: str, factory: Callable[[], TextToSpeech]) -> None:
    _PROVIDERS[name] = factory


def registered() -> list[str]:
    return sorted(_PROVIDERS)


def current() -> TextToSpeech:
    """The chosen provider, or a refusal. Never another one."""
    name = (settings.speech_provider or "").strip()
    factory = _PROVIDERS.get(name)
    if factory is None:
        raise Unavailable("provider_unknown")
    return factory()


from app.services.speech import local as _local  # noqa: E402

register("local", _local.LocalTextToSpeech)
