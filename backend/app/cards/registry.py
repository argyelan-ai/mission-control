"""The card kinds registry — backend twin of the frontend extension point
``chat.card`` (ADR-113 §2; ``frontend-v2/src/extensionPoints/chatCards.tsx``).

Only ``resolved`` card kinds live here: kinds whose data MC fetches when the
card is shown, with the viewer's rights. ``inline`` entries (switch, notice,
error, event, text) draw from the chat event itself and have no backend twin.

A kind is one :class:`CardKind`: its data shape, its resolver, the right a
viewer needs to see the target, whether a snapshot is stored with the card,
and whether it may appear in a sealed chat. Adding a kind is one
``register(CardKind(kind="<id>", …))`` call inside ``app/cards/`` — never a
branch in shared code. Write the kind as that literal: the frontend parity
test (``extensionPoints/__tests__/chatCards.parity.test.ts``) reads it from
source and checks every ``resolved`` frontend entry has a twin here and the
other way round.

Empty until the first resolver lands (``run``, PR K1).

The registry is closed to foreign building blocks (``OPEN_TO_EXTENSIONS``):
a foreign resolver or renderer in a sealed chat would sit outside the
plain-text rule. Opening it needs its own ADR; a guard
(``tests/test_card_registry.py``) fails when code outside ``app/cards/``
registers a kind.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

#: ADR-113 §2: ``chat.card`` stays closed to foreign building blocks.
OPEN_TO_EXTENSIONS = False

#: Same id rule as the frontend registries (``ENTRY_ID_RE``).
KIND_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")

#: ``resolve(session, viewer, ref)`` → the card's data, or ``None`` when the
#: target is gone or the viewer may not see it (both give the same "gone").
Resolver = Callable[[AsyncSession, Any, str], Awaitable[dict | None]]


@dataclass(frozen=True)
class CardKind:
    #: The card kind, same id as the frontend ``chat.card`` entry.
    kind: str
    #: Field name → type name of the data the resolver returns.
    schema: Mapping[str, str]
    resolve: Resolver
    #: The right a viewer needs to see the target; the resolver checks it.
    read_right: str
    #: A snapshot is stored with the card (only where the past value matters).
    snapshot: bool = False
    #: The kind may appear in a sealed chat.
    sealed_ok: bool = False


REGISTRY: dict[str, CardKind] = {}


def register(kind: CardKind) -> CardKind:
    if not KIND_RE.match(kind.kind):
        raise ValueError(f"malformed card kind {kind.kind!r}")
    if kind.kind in REGISTRY:
        raise ValueError(f"card kind {kind.kind!r} registered twice")
    REGISTRY[kind.kind] = kind
    return kind


def get(kind: str) -> CardKind | None:
    return REGISTRY.get(kind)


def all_kinds() -> list[CardKind]:
    return list(REGISTRY.values())
