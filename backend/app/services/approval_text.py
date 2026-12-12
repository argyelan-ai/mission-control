"""Approval card words as code + params, built from the card's structured payload.

A card's ``description`` is the English fallback sentence (Telegram/Slack,
logs, API clients). The web card renders ``payload["i18n"]`` (code + params,
``activity.i18n_payload``) from the UI catalogs under ``serverText.<code>`` in
the viewer's language, so a German UI never shows an English sentence and the
other way round.

The builders here read the same structured fields the card already carries.
Creation sites use them to stamp the code; ``with_legacy_i18n`` uses them to
give rows written before the code existed one at read time. A row without the
fields keeps its stored description.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.services.activity import i18n_payload


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def spawn_agent(payload: dict[str, Any]) -> dict | None:
    name, role, reason = (_text(payload.get(k)) for k in ("name", "role", "reason"))
    if not (name and role):
        return None
    return i18n_payload("approval_spawn_agent", {"name": name, "role": role, "reason": reason[:120]})


def clarification_question(payload: dict[str, Any]) -> dict | None:
    agent, question = _text(payload.get("agent_name")), _text(payload.get("question"))
    if not (agent and question):
        return None
    return i18n_payload("approval_clarification_question", {"agent": agent, "question": question[:300]})


def blocker_decision(payload: dict[str, Any]) -> dict | None:
    task = _text(payload.get("task_title"))
    if not task:
        return None
    agent = _text(payload.get("blocked_agent_name"))
    if agent:
        return i18n_payload("approval_blocker_decision", {"agent": agent, "task": task})
    return i18n_payload("approval_blocker_decision_no_agent", {"task": task})


# Approval types whose older rows carry enough structured fields to name them.
_FROM_PAYLOAD: dict[str, Callable[[dict[str, Any]], dict | None]] = {
    "spawn_agent": spawn_agent,
    "clarification_question": clarification_question,
    "blocker_decision": blocker_decision,
}


def with_legacy_i18n(row: dict[str, Any]) -> dict[str, Any]:
    """``row`` (a serialised approval) with ``payload["i18n"]`` filled in when
    it is missing and the payload has the fields for it; otherwise unchanged."""
    payload = row.get("payload")
    if not isinstance(payload, dict) or "i18n" in payload:
        return row
    build = _FROM_PAYLOAD.get(row.get("action_type") or "")
    code = build(payload) if build else None
    if code is None:
        return row
    return {**row, "payload": {**payload, "i18n": code}}
