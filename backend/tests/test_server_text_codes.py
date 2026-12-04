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
    return set()


def backend_codes() -> set[str]:
    codes: set[str] = set()
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "i18n_payload" and node.args:
                codes |= _first_strings(node.args[0])
            for kw in node.keywords:
                if kw.arg == "i18n" and isinstance(kw.value, ast.Tuple) and kw.value.elts:
                    codes |= _first_strings(kw.value.elts[0])
    return codes


def test_scan_finds_the_codes() -> None:
    assert {"agent_config_synced", "dispatch_escalation", "comms_brake"} <= backend_codes()


@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_code_has_catalog_words(locale: str) -> None:
    catalog = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))
    words = catalog.get("serverText", {})
    assert sorted(backend_codes() - set(words)) == []


def test_payload_shape() -> None:
    assert i18n_payload("x", {"a": 1}) == {"code": "x", "params": {"a": 1}}
    assert i18n_payload("x") == {"code": "x", "params": {}}
