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

Each provider says where it runs (``where``: ``home`` or ``cloud``) and
whether the browser streams to it directly (``live``). A live provider hands
out a short-lived token (``live_token``) so the browser can connect without
ever seeing the provider's key; the route asks for a provider by its name
(``get``), and a device names the one its owner chose in Settings.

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


class Exhausted(DictationError):
    """The provider refuses because the account's quota is used up."""

    status = 429


class Busy(DictationError):
    """The provider (or this server's per-person limit) says: not now."""

    status = 429


class NotLive(DictationError):
    """The provider has no live text: it takes whole recordings only."""

    status = 409


class SpeechToText(Protocol):
    name: str
    #: ``home``: the operator's own machine; ``cloud``: a service on the internet.
    where: str
    #: True: the browser streams to the provider itself with a ``live_token``.
    live: bool

    async def transcribe(
        self, audio: bytes, *, filename: str, language: str | None = None
    ) -> str: ...

    async def available(self) -> bool: ...


class LiveSpeechToText(SpeechToText, Protocol):
    async def live_token(self, *, max_seconds: int) -> dict:
        """``{"token", "url", "model_id", "expires_in_s"}`` for the browser.
        Never the key."""
        ...

    async def unavailable_reason(self) -> str | None:
        """Why ``available()`` is false, as a stable code (``None``: it is not)."""
        ...


_PROVIDERS: dict[str, Callable[[], SpeechToText]] = {}


def register(name: str, factory: Callable[[], SpeechToText]) -> None:
    _PROVIDERS[name] = factory


def registered() -> list[str]:
    return sorted(_PROVIDERS)


def get(name: str | None) -> SpeechToText:
    """The provider with this name — or a refusal. Never another one.
    ``None`` or empty: the install's default (``dictation_provider``)."""
    chosen = (name or "").strip() or (settings.dictation_provider or "").strip()
    factory = _PROVIDERS.get(chosen)
    if factory is None:
        raise Unavailable("provider_unknown")
    return factory()


def current() -> SpeechToText:
    """The install's default provider — or a refusal. Never another one."""
    return get(None)


def catalog() -> list[dict]:
    """What Settings offers: each registered provider, where it runs and
    whether it gives live text. Sorted by name; nothing is probed."""
    out = []
    for name in registered():
        p = _PROVIDERS[name]()
        out.append({"name": name, "where": p.where, "live": bool(p.live)})
    return out


from app.services.dictation import elevenlabs as _elevenlabs  # noqa: E402
from app.services.dictation import local as _local  # noqa: E402

register("local", _local.LocalSpeechToText)
register("elevenlabs", _elevenlabs.ElevenLabsSpeechToText)
