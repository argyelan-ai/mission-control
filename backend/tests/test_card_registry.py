"""Card kinds registry — the backend twin of the frontend extension point
``chat.card`` (ADR-113 §2, PR R).

Pins the contract the later card PRs (W, K1) build on:

- the registry is empty until the first resolver lands (``run`` in K1);
- one kind is one entry: a duplicate or malformed kind is refused;
- every registered kind is declared literally as ``CardKind(kind="…"``, so
  the frontend parity test (``extensionPoints/__tests__/chatCards.parity.test.ts``)
  can read it;
- the registry is closed to foreign building blocks
  (``OPEN_TO_EXTENSIONS = False``): only modules inside ``app/cards/`` may
  register a kind.

Sabotage probes: drop the duplicate check in ``register`` → red; call
``cards.registry.register`` from a module outside ``app/cards/`` → red.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.cards import registry as cards

APP = Path(__file__).resolve().parents[1] / "app"
CARDS_DIR = APP / "cards"


async def _resolve(session, viewer, ref):  # pragma: no cover - never called
    return None


def _kind(name: str, **over) -> cards.CardKind:
    fields = dict(kind=name, schema={"title": "str"}, resolve=_resolve, read_right="chat:read")
    fields.update(over)
    return cards.CardKind(**fields)


@pytest.fixture
def scratch():
    added: list[str] = []
    yield added
    for k in added:
        cards.REGISTRY.pop(k, None)


def test_registry_is_empty_until_the_first_resolver():
    assert cards.REGISTRY == {}


def test_closed_to_extensions():
    assert cards.OPEN_TO_EXTENSIONS is False


def test_register_adds_one_entry(scratch):
    k = _kind("dummy-run")
    scratch.append(k.kind)
    assert cards.register(k) is k
    assert cards.get("dummy-run") is k
    assert cards.get("nope") is None
    assert [c.kind for c in cards.all_kinds()] == ["dummy-run"]


def test_duplicate_kind_is_refused(scratch):
    scratch.append("dummy-run")
    cards.register(_kind("dummy-run"))
    with pytest.raises(ValueError, match="registered twice"):
        cards.register(_kind("dummy-run"))


@pytest.mark.parametrize("bad", ["", "Run", "-run", "run card", "run_card"])
def test_malformed_kind_is_refused(bad):
    with pytest.raises(ValueError, match="malformed"):
        cards.register(_kind(bad))
    assert bad not in cards.REGISTRY


def test_defaults_are_the_safe_ones():
    k = _kind("dummy-run")
    assert k.snapshot is False
    assert k.sealed_ok is False


def _py_files(root: Path):
    return [p for p in root.rglob("*.py") if "__pycache__" not in p.parts]


def test_every_registered_kind_is_declared_literally():
    """The frontend parity test reads ``CardKind(kind="<id>"`` from source."""
    source = "\n".join(p.read_text(encoding="utf-8") for p in _py_files(CARDS_DIR))
    declared = set(re.findall(r'\bCardKind\(\s*kind\s*=\s*"([a-z0-9][a-z0-9.-]*)"', source))
    assert set(cards.REGISTRY) <= declared


def test_only_app_cards_registers_card_kinds():
    """Closed registry: no vertical, router or service outside ``app/cards/``
    adds a card kind (ADR-113 §2, ``open_to_extensions = false``)."""
    pattern = re.compile(r"\b(?:cards|card_registry|registry)\.register\(\s*CardKind\(|from app\.cards\.registry import[^\n]*\bregister\b")
    writers = sorted(
        str(p.relative_to(APP))
        for p in _py_files(APP)
        if CARDS_DIR not in p.parents and pattern.search(p.read_text(encoding="utf-8"))
    )
    assert writers == []
