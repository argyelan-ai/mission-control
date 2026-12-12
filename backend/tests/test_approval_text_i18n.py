"""Approval cards never show a finished backend sentence in one language.

Every place in the backend that creates an approval card stamps the card's
words as code + params (``payload["i18n"]``, see ``app.services.approval_text``)
so the web card renders them from the UI catalogs in the viewer's language.
The English ``description`` next to it stays the fallback for Telegram/Slack,
logs and rows written before the code existed.

``test_server_text_codes.py`` already checks that every code has words in both
catalogs; this file checks that no approval creation site forgets the code, and
that old rows with the structured fields still get one when they are listed.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.services import approval_text

APP = Path(__file__).resolve().parents[1] / "app"

# Approval types whose web card does not render the backend description, or
# whose description is the requesting agent's own words (content, not UI prose).
EXEMPT: dict[str, str] = {
    "install_skill": "own InstallRequestCard, built from structured payload",
    "install_plugin": "own InstallRequestCard",
    "install_mcp": "own InstallRequestCard",
    "uninstall_skill": "own InstallRequestCard",
    "uninstall_plugin": "own InstallRequestCard",
    "uninstall_mcp": "own InstallRequestCard",
    "x_post": "own XPostApprovalCard (tweet preview)",
    "bench_result": "own BenchResultCard",
    "<agent request>": "agent-authored description via POST /agent/boards/{id}/approvals",
}

# Functions that create a card for a caller-supplied type (the caller carries
# the code), or only install/uninstall types (own InstallRequestCard).
PASS_THROUGH = {"enforce_autonomy", "agent_request_approval", "create_install_request"}


def _module_constants(tree: ast.Module) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out[target.id] = node.value.value
    return out


def _action_type(call: ast.Call, constants: dict[str, str]) -> str:
    for kw in call.keywords:
        if kw.arg == "action_type":
            if isinstance(kw.value, ast.Constant):
                return str(kw.value.value)
            if isinstance(kw.value, ast.Name):
                return constants.get(kw.value.id, f"<name:{kw.value.id}>")
            return "<expr>"
        if kw.arg is None:  # **payload.model_dump()
            return "<agent request>"
    if call.args and isinstance(call.args[0], (ast.Constant, ast.Name)):
        arg = call.args[0]
        return str(arg.value) if isinstance(arg, ast.Constant) else constants.get(arg.id, f"<name:{arg.id}>")
    return "<expr>"


def _stamps_i18n(func: ast.AST) -> bool:
    """True when the function puts a code next to the text: an ``i18n_payload``
    / ``approval_text`` call, or an ``"i18n"`` payload key fed by a parameter."""
    for node in ast.walk(func):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "i18n_payload":
                return True
            if isinstance(node.func, ast.Attribute) and getattr(node.func.value, "id", None) == "approval_text":
                return True
        if isinstance(node, ast.Constant) and node.value == "i18n":
            return True
    return False


def creation_sites() -> list[tuple[str, str, str, bool]]:
    """(file, function, action_type, stamps_i18n) for every ``Approval(...)``
    and every ``enforce_autonomy(...)`` call in the backend."""
    sites: list[tuple[str, str, str, bool]] = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = _module_constants(tree)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name not in {"Approval", "enforce_autonomy"} or func.name in PASS_THROUGH:
                    continue
                if name == "Approval" and not node.keywords:
                    continue
                sites.append((
                    str(path.relative_to(APP)), func.name,
                    _action_type(node, constants), _stamps_i18n(func),
                ))
    return sites


def test_scan_finds_the_creation_sites() -> None:
    types = {t for _f, _fn, t, _s in creation_sites()}
    assert {"spawn_agent", "clarification_question", "blocker_decision", "adr_gate",
            "loop_gate", "group_gate", "comms_continue"} <= types


def test_every_approval_type_carries_catalog_words() -> None:
    missing = [
        f"{f}::{fn} ({t})"
        for f, fn, t, stamps in creation_sites()
        if t not in EXEMPT and not stamps
    ]
    assert missing == [], (
        "These approval cards would show the backend sentence in one language. "
        "Put i18n_payload(<code>, params) into payload['i18n'] and add the code "
        "under serverText in messages/en.json and de.json: " + ", ".join(missing)
    )


def test_no_unresolved_action_types() -> None:
    odd = [f"{f}::{fn} ({t})" for f, fn, t, _s in creation_sites() if t.startswith("<") and t not in EXEMPT]
    assert odd == []


# ── rows written before their creator stamped a code ──────────────────────


@pytest.mark.parametrize(
    ("action_type", "payload", "code", "params"),
    [
        (
            "spawn_agent",
            {"name": "Scout", "role": "researcher", "reason": "needs web research"},
            "approval_spawn_agent",
            {"name": "Scout", "role": "researcher", "reason": "needs web research"},
        ),
        (
            "clarification_question",
            {"agent_name": "worker", "question": "Which branch?"},
            "approval_clarification_question",
            {"agent": "worker", "question": "Which branch?"},
        ),
        (
            "blocker_decision",
            {"blocked_agent_name": "worker", "task_title": "Fix login"},
            "approval_blocker_decision",
            {"agent": "worker", "task": "Fix login"},
        ),
        (
            "blocker_decision",
            {"task_title": "Fix login"},
            "approval_blocker_decision_no_agent",
            {"task": "Fix login"},
        ),
    ],
)
def test_old_row_with_structured_fields_gets_a_code(action_type, payload, code, params) -> None:
    row = {"action_type": action_type, "description": "old sentence", "payload": payload}
    out = approval_text.with_legacy_i18n(row)
    assert out["payload"]["i18n"] == {"code": code, "params": params}
    assert out["description"] == "old sentence"


@pytest.mark.parametrize(
    "row",
    [
        {"action_type": "spawn_agent", "description": "d", "payload": {"name": "Scout"}},
        {"action_type": "blocker_decision", "description": "d", "payload": {"source": "lifecycle_watchdog"}},
        {"action_type": "dependency_zombie", "description": "d", "payload": None},
        {"action_type": "spawn_agent", "description": "d", "payload": None},
    ],
)
def test_old_row_without_the_fields_keeps_its_description(row) -> None:
    assert approval_text.with_legacy_i18n(dict(row)) == row


def test_a_stamped_code_is_never_overwritten() -> None:
    stamped = {"code": "approval_spawn_agent", "params": {"name": "A", "role": "r", "reason": "x"}}
    row = {
        "action_type": "spawn_agent", "description": "d",
        "payload": {"name": "B", "role": "r", "reason": "y", "i18n": stamped},
    }
    assert approval_text.with_legacy_i18n(row)["payload"]["i18n"] == stamped


# ── end to end: the spawn request stamps the code; the list fills old rows ──


async def test_spawn_request_stamps_the_card_words_and_an_english_fallback(client):
    import uuid

    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.approval import Approval
    from tests.conftest import test_engine
    from tests.test_operator_gates_pr_v import LEAD_SCOPES, _board_lead

    _, token = await _board_lead(LEAD_SCOPES)
    name = f"Spawn {uuid.uuid4().hex[:6]}"
    resp = await client.post("/api/v1/agent/agents/request-spawn", json={
        "name": name, "role": "developer", "reason": "needs a second pair of hands",
        "scopes": ["tasks:read", "chat:write"],
    }, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        approval = await s.get(Approval, uuid.UUID(resp.json()["approval_id"]))
    assert approval.payload["i18n"] == {
        "code": "approval_spawn_agent",
        "params": {"name": name, "role": "developer", "reason": "needs a second pair of hands"},
    }
    assert approval.payload["name"] == name  # the structured fields stay as they were
    assert approval.description.endswith(f"requests a new agent '{name}' (developer): needs a second pair of hands")


async def test_list_gives_an_old_row_its_code(auth_client):
    from tests.test_operator_gates_pr_v import _pending

    old_id = await _pending("spawn_agent", {"name": "Scout", "role": "researcher", "reason": "web"})
    bare_id = await _pending("dependency_zombie", None)
    resp = await auth_client.get("/api/v1/approvals")
    assert resp.status_code == 200, resp.text
    rows = {r["id"]: r for r in resp.json()}
    assert rows[str(old_id)]["payload"]["i18n"]["code"] == "approval_spawn_agent"
    assert rows[str(old_id)]["description"] == "gate probe"
    assert "i18n" not in (rows[str(bare_id)]["payload"] or {})
