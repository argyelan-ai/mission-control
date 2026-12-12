"""Display texts the backend sends as code + params (``emit_event(i18n=…)``,
``i18n_payload(…)``) have words in both UI catalogs under ``serverText``
(language audit 2026-12-04: finished English or German sentences from the
backend broke "one language per screen"). A new code without catalog words
turns this red. The English ``title``/``description`` next to the code stays
the fallback for API clients."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from app.services.activity import i18n_payload

APP = Path(__file__).resolve().parents[1] / "app"
MESSAGES = Path(__file__).resolve().parents[2] / "frontend-v2" / "messages"


def _first_strings(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _first_strings(node.body) | _first_strings(node.orelse)
    if isinstance(node, ast.BoolOp):  # `reason.code or "approval_promote"`
        return set().union(*(_first_strings(v) for v in node.values))
    return set()


# Helpers that take a catalog code as a positional argument other than the
# first: (file, function) -> argument index. dispatch_gating's
# `_reason(text, code, **params)`; other modules have unrelated `_reason`s.
CODE_ARG = {("dispatch_gating.py", "_reason"): 1}


def backend_codes() -> set[str]:
    codes: set[str] = set()
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "i18n_payload" and node.args:
                codes |= _first_strings(node.args[0])
            index = CODE_ARG.get((path.name, name))
            if index is not None and len(node.args) > index:
                codes |= _first_strings(node.args[index])
            for kw in node.keywords:
                if kw.arg in ("i18n", "body_i18n") and isinstance(kw.value, ast.Tuple) and kw.value.elts:
                    codes |= _first_strings(kw.value.elts[0])
    return codes | assigned_codes()


def assigned_codes() -> set[str]:
    """Codes that reach ``i18n=`` through a variable named ``*_code``
    (``outcome_text, outcome_code = "...", "review_stuck_noticed"``)."""
    codes: set[str] = set()
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.endswith("_code"):
                    codes |= _first_strings(node.value)
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    for t, v in zip(target.elts, node.value.elts):
                        if isinstance(t, ast.Name) and t.id.endswith("_code"):
                            codes |= _first_strings(v)
    return codes


def test_scan_finds_the_codes() -> None:
    assert {"agent_config_synced", "dispatch_escalation", "comms_brake"} <= backend_codes()


def test_scan_finds_indirectly_passed_codes() -> None:
    """Codes that do not sit as the first literal of ``i18n_payload``/``i18n=``
    (PR #1140 review: the scan missed them, so a missing catalog entry would
    stay green): promote reasons, notice bodies, review-stuck outcomes and
    the ``reason.code or ...`` default."""
    assert {
        "approval_promote_policy", "approval_promote_risky_tags", "approval_promote_mixed_parent",
        "approval_promote_missing_credentials", "approval_promote",
        "dispatch_escalation_body", "approval_dependency_zombie", "approval_lead_escalation",
        "review_stuck_noticed", "review_stuck_approval",
    } <= backend_codes()


@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_code_has_catalog_words(locale: str) -> None:
    catalog = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))
    words = catalog.get("serverText", {})
    assert sorted(backend_codes() - set(words)) == []


def test_payload_shape() -> None:
    assert i18n_payload("x", {"a": 1}) == {"code": "x", "params": {"a": 1}}
    assert i18n_payload("x") == {"code": "x", "params": {}}
