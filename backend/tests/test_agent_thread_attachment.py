"""Agents attach files to thread messages (group chat, 07.09.2026).

Live finding (group "Nav-Pattern", 07.09.): The operator asked for screenshots,
both agents answered "technically not possible" — rightly so: `mc msg
--vault-path` travels only via the chat mirror (Slack/Telegram), and
groups do not mirror (ADR-075); `mc report --photo` needs a task,
which a group does not have; `~/.mc/references` is read-only in the container.

The route here is the same as for the operator upload in the sessions chat (#330):
multipart upload, stored as an AGENT reference, absolute path returned — the
CLI appends it as an `[Anhang: <pfad>]` line to the message, and the
frontend turns that into the familiar tile. No new protocol.
"""
import os

import pytest
from httpx import AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.reference_file import ReferenceFile
from tests.test_group_agent_post import _make_group, _make_member


@pytest.fixture
def references_root(tmp_path, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    return tmp_path / ".mc" / "references"


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_member_uploads_an_attachment_for_a_group_thread(
    client: AsyncClient, async_session: AsyncSession, references_root
):
    alpha, _ = await _make_member(async_session, "Alpha", "alpha")
    beta, beta_token = await _make_member(async_session, "Beta", "beta")
    _group, thread = await _make_group(async_session, [alpha, beta])

    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/attachment",
        headers=_auth(beta_token),
        files={"file": ("mockup.png", b"\x89PNG-bytes", "image/png")},
    )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "mockup.png"
    assert body["isImage"] is True
    assert body["bytes"] == len(b"\x89PNG-bytes")
    assert body["root"] == "references"
    # Absolute path to a real file — exactly this string lands as the
    # `[Anhang: …]` line in the message, and the tile in the frontend fetches
    # the bytes via the files endpoint (root/subpath).
    assert body["path"].startswith(str(references_root))
    assert os.path.isfile(body["path"])
    assert open(body["path"], "rb").read() == b"\x89PNG-bytes"

    rows = (
        await async_session.exec(
            select(ReferenceFile).where(ReferenceFile.agent_id == beta.id)
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].uploaded_by == "agent"
    assert body["subpath"] == rows[0].rel_path


@pytest.mark.asyncio
async def test_non_member_gets_404_and_nothing_is_stored(
    client: AsyncClient, async_session: AsyncSession, references_root
):
    """As with the message endpoint: 404 for "does not exist" AND "not
    yours" — an agent must not probe other people's conversations."""
    alpha, _ = await _make_member(async_session, "Alpha", "alpha")
    _stranger, stranger_token = await _make_member(async_session, "Gamma", "gamma")
    _group, thread = await _make_group(async_session, [alpha])

    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/attachment",
        headers=_auth(stranger_token),
        files={"file": ("mockup.png", b"bytes", "image/png")},
    )

    assert resp.status_code == 404, resp.text
    rows = (await async_session.exec(select(ReferenceFile))).all()
    assert rows == []
    assert not references_root.exists() or not any(references_root.rglob("*"))


@pytest.mark.asyncio
async def test_empty_file_is_rejected(
    client: AsyncClient, async_session: AsyncSession, references_root
):
    alpha, alpha_token = await _make_member(async_session, "Alpha", "alpha")
    _group, thread = await _make_group(async_session, [alpha])

    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/attachment",
        headers=_auth(alpha_token),
        files={"file": ("leer.png", b"", "image/png")},
    )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_cli_multipart_body_is_accepted_by_the_endpoint(
    client: AsyncClient, async_session: AsyncSession, references_root
):
    """Contract CLI ↔ backend: `mc msg --attach` builds the multipart body
    by hand (stdlib, no requests). Here exactly this body goes to the
    real endpoint — otherwise the CLI unit test would only be self-consistent."""
    import sys
    from pathlib import Path

    mc_cli_path = Path(__file__).resolve().parents[2] / "scripts" / "mc-cli"
    if str(mc_cli_path) not in sys.path:
        sys.path.insert(0, str(mc_cli_path))
    from mc_cli.client import encode_multipart

    alpha, _ = await _make_member(async_session, "Alpha", "alpha")
    beta, beta_token = await _make_member(async_session, "Beta", "beta")
    _group, thread = await _make_group(async_session, [alpha, beta])

    content_type, body = encode_multipart("file", "shot.png", b"\x89PNG-cli", "image/png")
    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/attachment",
        headers={**_auth(beta_token), "Content-Type": content_type},
        content=body,
    )

    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["name"] == "shot.png"
    assert data["bytes"] == len(b"\x89PNG-cli")
    with open(data["path"], "rb") as fh:
        assert fh.read() == b"\x89PNG-cli"
