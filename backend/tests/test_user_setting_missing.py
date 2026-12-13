"""GET /api/v1/settings/{key} for a key the user never stored.

"Nothing stored" is the normal state for every new user (nav.layout,
ui.language, voice_language all fall back to a default). It must not be an
HTTP error: a 404 lands as a red line in the browser console and network log
on every page load. The route answers 200 with ``value: null`` instead.
"""

import pytest


@pytest.mark.asyncio
async def test_missing_user_setting_is_200_with_null_value(auth_client):
    resp = await auth_client.get("/api/v1/settings/nav.layout")
    assert resp.status_code == 200
    assert resp.json() == {"key": "nav.layout", "value": None}


@pytest.mark.asyncio
async def test_stored_user_setting_still_returns_its_value(auth_client):
    value = {"v": 1, "main": ["chat"], "more": [], "off": []}
    put = await auth_client.put("/api/v1/settings/nav.layout", json={"value": value})
    assert put.status_code == 200
    got = await auth_client.get("/api/v1/settings/nav.layout")
    assert got.status_code == 200
    assert got.json() == {"key": "nav.layout", "value": value}


@pytest.mark.asyncio
async def test_missing_setting_of_another_user_is_not_leaked(auth_client, async_session):
    """The null answer is per user: another user's stored row stays invisible."""
    import uuid

    from app.models.user import User
    from app.models.user import UserSettings

    other = User(id=uuid.uuid4(), email="other@example.com", name="Other", role="viewer", password_hash="x")
    async_session.add(other)
    await async_session.commit()
    async_session.add(UserSettings(user_id=other.id, key="nav.layout", value={"v": 1}))
    await async_session.commit()

    resp = await auth_client.get("/api/v1/settings/nav.layout")
    assert resp.status_code == 200
    assert resp.json()["value"] is None
