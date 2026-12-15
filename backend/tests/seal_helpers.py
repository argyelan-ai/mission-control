"""The one shared test helper for ADR-110 §7's strict emit points.

Since PR 2 every transcript adapter's parser (and ``PreviewChannelTail``)
raises ``SealStateUnknown`` unless the place's ``sealed`` is a real
``bool``. Tests that parse with a stand-in agent (``adapter_for(None)``, a
``SimpleNamespace`` without ``sealed``, a tailer started without an agent)
say "not sealed" explicitly through this module — never by loosening the
emit point. ``tests/test_seal_emit_points.py`` holds the strict behaviour.
"""
from __future__ import annotations

import pytest

from app.services import transcript_adapters


def unsealed(adapter):
    """``adapter`` with ``sealed=False`` (its parser re-wrapped)."""
    return transcript_adapters.with_seal(adapter, False)


@pytest.fixture
def unsealed_stand_in(monkeypatch):
    """``adapter_for(None)`` — the agent a tailer started without an agent
    (tests only) reads with — answers an unsealed adapter."""
    original = transcript_adapters.adapter_for

    def adapter_for(agent):
        adapter = original(agent)
        return unsealed(adapter) if agent is None else adapter

    monkeypatch.setattr(transcript_adapters, "adapter_for", adapter_for)
    return adapter_for
