"""The keys MC keeps itself (ADR-121 §8): a place's token and a sealed
place's are not on the secrets page, are counted in one line, and nobody
creates, changes or deletes one there (409 ``managed_secret``)."""
from __future__ import annotations

from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.secret import Secret
from app.services import place_tokens, sealed_places
from app.services.encryption import decrypt, encrypt
from tests.conftest import test_engine
from tests.test_credentials_admin_only import _call

PLACE = place_tokens.TOKEN_KEY_PREFIX + "ab12"
SEALED = sealed_places.TOKEN_KEY_PREFIX + "omp"


async def _keys() -> None:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add_all([
            Secret(key=PLACE, encrypted_value=encrypt("p"), provider=place_tokens.TOKEN_PROVIDER),
            Secret(key=SEALED, encrypted_value=encrypt("s"), provider=sealed_places.TOKEN_PROVIDER),
            # Named like neither, but kept by MC all the same.
            Secret(key="another_place_key", encrypted_value=encrypt("q"), provider=place_tokens.TOKEN_PROVIDER),
            Secret(key="openai_api_key", encrypted_value=encrypt("sk-x"), provider="openai"),
        ])
        await s.commit()


async def test_the_list_shows_only_the_operators_keys_and_counts_the_others(client: AsyncClient):
    await _keys()
    listed = await _call(client, "operator", "GET", "/api/v1/secrets", None)
    assert listed.status_code == 200, listed.text
    assert [s["key"] for s in listed.json()] == ["openai_api_key"]
    counted = await _call(client, "operator", "GET", "/api/v1/secrets/managed", None)
    assert counted.status_code == 200, counted.text
    assert counted.json() == {"places": 2, "sealed": 1}
    assert (await _call(client, "viewer", "GET", "/api/v1/secrets/managed", None)).status_code == 403


async def test_nobody_changes_or_deletes_a_key_mc_keeps(client: AsyncClient):
    await _keys()
    for key in (PLACE, SEALED, "another_place_key"):
        changed = await _call(client, "admin", "PATCH", f"/api/v1/secrets/{key}", {"value": "mine"})
        assert (changed.status_code, changed.json()["detail"]) == (409, "managed_secret"), key
        deleted = await _call(client, "admin", "DELETE", f"/api/v1/secrets/{key}", None)
        assert (deleted.status_code, deleted.json()["detail"]) == (409, "managed_secret"), key
    async with AsyncSession(test_engine) as s:
        kept = await s.get(Secret, (await _secret_id(s, PLACE)))
        assert kept is not None and decrypt(kept.encrypted_value) == "p"


async def _secret_id(s: AsyncSession, key: str):
    from sqlmodel import select

    return (await s.exec(select(Secret.id).where(Secret.key == key))).one()


async def test_nobody_creates_one_by_its_owner_or_by_its_name(client: AsyncClient):
    for body in ({"key": "mine", "value": "x", "provider": place_tokens.TOKEN_PROVIDER},
                 {"key": "mine2", "value": "x", "provider": sealed_places.TOKEN_PROVIDER},
                 {"key": PLACE, "value": "x"}, {"key": SEALED, "value": "x", "provider": "openai"}):
        made = await _call(client, "admin", "POST", "/api/v1/secrets", body)
        assert (made.status_code, made.json()["detail"]) == (409, "managed_secret"), body


async def test_the_operators_own_keys_work_as_before(client: AsyncClient):
    await _keys()
    made = await _call(client, "admin", "POST", "/api/v1/secrets", {"key": "slack_bot_token", "value": "x"})
    assert made.status_code == 201, made.text
    changed = await _call(client, "admin", "PATCH", "/api/v1/secrets/openai_api_key", {"label": "mine"})
    assert changed.status_code == 200, changed.text
    deleted = await _call(client, "admin", "DELETE", "/api/v1/secrets/slack_bot_token", None)
    assert deleted.status_code == 204, deleted.text
