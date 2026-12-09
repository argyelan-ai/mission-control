"""jarvis_core — the channel-agnostic Jarvis persona, tools and text brain.

Shared package for all Jarvis channels (ADR-061):
- ``persona``   — channel-agnostic system prompt + channel addenda.
- ``channels``  — channel definitions (voice, telegram) with capabilities.
- ``tools``     — provider-neutral tool specs + handlers (with channel degradation).
- ``mc_client`` — transport-agnostic HTTP client for the MC backend.
- ``brain``     — ``JarvisBrain``: text mode with OpenAI function calling.

The ``voice_worker`` (LiveKit) imports persona + tools + mc_client; the
backend (Telegram inbound) additionally imports ``brain``. ``brain`` is
NOT imported eagerly, so pure voice environments that do not use it
stay lean.
"""

from jarvis_core import channels, persona, tools

__all__ = ["channels", "persona", "tools"]
