"""Approval card words as code + params, built from the card's structured payload.

A card's ``description`` is the English fallback sentence (Telegram/Slack,
logs, API clients). The web card renders ``payload["i18n"]`` (code + params,
``activity.i18n_payload``) from the UI catalogs under ``serverText.<code>`` in
the viewer's language, so a German UI never shows an English sentence and the
other way round.

Creation sites stamp the code with the builders here; they always return one,
so a card never stores ``"i18n": None``. ``with_legacy_i18n`` gives rows
written before the code existed one at read time, from the same structured
fields the card carries; a row without those fields keeps its description.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.services.activity import i18n_payload


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def spawn_agent(name: str, role: str, reason: str) -> dict:
    return i18n_payload("approval_spawn_agent", {"name": name, "role": role, "reason": reason[:120]})


def clarification_question(agent: str, question: str) -> dict:
    return i18n_payload("approval_clarification_question", {"agent": agent, "question": question[:300]})


def blocker_decision(agent: str, task: str) -> dict:
    if agent:
        return i18n_payload("approval_blocker_decision", {"agent": agent, "task": task})
    return i18n_payload("approval_blocker_decision_no_agent", {"task": task})


# Older rows: a code only when the payload has the fields that name the card.


def _legacy_spawn_agent(payload: dict[str, Any]) -> dict | None:
    name, role, reason = (_text(payload.get(k)) for k in ("name", "role", "reason"))
    return spawn_agent(name, role, reason) if name and role else None


def _legacy_clarification_question(payload: dict[str, Any]) -> dict | None:
    agent, question = _text(payload.get("agent_name")), _text(payload.get("question"))
    return clarification_question(agent, question) if agent and question else None


def _legacy_blocker_decision(payload: dict[str, Any]) -> dict | None:
    task = _text(payload.get("task_title"))
    return blocker_decision(_text(payload.get("blocked_agent_name")), task) if task else None


# Approval types whose older rows carry enough structured fields to name them.
_FROM_PAYLOAD: dict[str, Callable[[dict[str, Any]], dict | None]] = {
    "spawn_agent": _legacy_spawn_agent,
    "clarification_question": _legacy_clarification_question,
    "blocker_decision": _legacy_blocker_decision,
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
