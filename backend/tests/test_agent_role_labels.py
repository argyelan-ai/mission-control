"""Every agent role code the backend defines has a label in both UI catalogs
(``agentRole.<code>``), so the UI never shows a raw code like "researcher"
on a German screen. A new ``AgentRole`` member without catalog words turns
this red."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.scopes import AgentRole

MESSAGES = Path(__file__).resolve().parents[2] / "frontend-v2" / "messages"


@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_agent_role_has_a_label(locale: str) -> None:
    catalog = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))
    labels = catalog.get("agentRole", {})
    assert sorted(labels) == sorted(r.value for r in AgentRole)
    assert all(isinstance(v, str) and v.strip() for v in labels.values())
