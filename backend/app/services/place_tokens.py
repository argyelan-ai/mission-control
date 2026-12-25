"""The token of a chat's place (ADR-121 §5, step P2).

A place token may act only on its own chat: the three harness routes of
``routers/chat_record.py`` (``/agent/me/chats/…``) and nothing else. It is
**not an agent token**: it has no ``agents`` row, so the one resolver every
agent dependency goes through (``auth._resolve_agent_from_token``) can never
return an agent for it — and refuses its shape before it looks. The only
dependency that turns it into an identity is ``scopes.require_agent_or_place``,
and the routes that carry it are exactly ``sealed_routes.PLACE_TOKEN_ROUTES``
(``tests/test_place_token_routes.py`` walks every route of the app).

The clear text lives only in the vault, under its own provider ``mc-place``
(as ``mc-sealed`` does in ``sealed_places.py``; never ``mc-agent``, which
``/internal/bootstrap`` serves), and later in the place guard (P4). The token
names its place (``mcplace_<place id>_<secret>``), so a lookup reads one
vault row and compares SHA-256 digests in constant time; a token whose place
row is gone is refused even if its vault row were left behind.

The manager (``services/places.py``) issues one at a place's first start and
hands the clear text to the guard only.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_place import ChatPlace
from app.models.secret import Secret
from app.services.encryption import safe_decrypt

#: Vault provider of place tokens. Not ``mc-agent`` (served to containers by
#: ``/internal/bootstrap``) and not ``mc-sealed``.
TOKEN_PROVIDER = "mc-place"
TOKEN_KEY_PREFIX = "mc_place_token_"
PREFIX = "mcplace_"
_SHAPE = re.compile(r"mcplace_([0-9a-f]{32})_[A-Za-z0-9_-]{43}")


def is_place_token(raw: str | None) -> bool:
    """Has ``raw`` the shape of a place token (no lookup)."""
    return bool(raw) and raw.startswith(PREFIX)


def token_key(place_id: uuid.UUID) -> str:
    return f"{TOKEN_KEY_PREFIX}{place_id.hex}"


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


async def _secret(session: AsyncSession, place_id: uuid.UUID) -> Secret | None:
    rows = await session.exec(
        select(Secret).where(Secret.key == token_key(place_id), Secret.provider == TOKEN_PROVIDER)
    )
    return rows.first()


async def issue(session: AsyncSession, place: ChatPlace) -> str:
    """A new token for ``place``; replaces the one it had. Commits. The
    clear text is returned once and otherwise only kept in the vault."""
    from app.services.secrets_helper import upsert_secret_by_key

    raw = f"{PREFIX}{place.id.hex}_{secrets.token_urlsafe(32)}"
    await upsert_secret_by_key(
        session, token_key(place.id), raw, provider=TOKEN_PROVIDER,
        label=f"Place token: {place.id}",
        description="MC token of a chat's place; held by the place guard only (ADR-121 §5)",
    )
    return raw


async def token_of(session: AsyncSession, place_id: uuid.UUID) -> str | None:
    """The clear text of ``place_id``'s token, for the guard's list only."""
    secret = await _secret(session, place_id)
    return safe_decrypt(secret.encrypted_value) if secret else None


async def resolve(session: AsyncSession, raw: str) -> ChatPlace | None:
    """The place ``raw`` belongs to, or None."""
    match = _SHAPE.fullmatch(raw or "")
    if match is None:
        return None
    place_id = uuid.UUID(hex=match.group(1))
    place = await session.get(ChatPlace, place_id)
    if place is None:
        return None
    secret = await _secret(session, place_id)
    stored = safe_decrypt(secret.encrypted_value) if secret else None
    if not stored or not hmac.compare_digest(_digest(raw), _digest(stored)):
        return None
    return place


async def remove(session: AsyncSession, place: ChatPlace) -> None:
    """Withdraw the token and delete the place, in one commit."""
    secret = await _secret(session, place.id)
    if secret is not None:
        await session.delete(secret)
    await session.delete(place)
    await session.commit()
