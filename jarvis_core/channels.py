"""Channel definitions for Jarvis (ADR-061).

A ``Channel`` describes the route through which the operator talks to Jarvis and
which capabilities that route has. The tool handlers (``jarvis_core.tools``)
degrade their behaviour based on these capabilities:

- ``supports_cards`` — can push visual cards to a display (voice drawer).
  Telegram has no such display → show_* returns text/link instead.
- ``supports_graph_highlight`` — can remote-control the 3D memory graph (only at the
  desk / in the voice frontend). Telegram → polite refusal.
- ``persona_addendum`` — the channel-specific part of the system prompt.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Channel:
    """Ein Interaktionskanal (voice, telegram, ...)."""

    name: str
    label: str
    supports_cards: bool
    supports_graph_highlight: bool


# Voice: spoken channel with voice-drawer display (cards) and 3D graph.
VOICE = Channel(
    name="voice",
    label="Voice",
    supports_cards=True,
    supports_graph_highlight=True,
)

# Telegram: reiner Text-/Sprachnachrichten-Kanal, kein Display, kein Graph.
TELEGRAM = Channel(
    name="telegram",
    label="Telegram",
    supports_cards=False,
    supports_graph_highlight=False,
)


BY_NAME = {c.name: c for c in (VOICE, TELEGRAM)}
