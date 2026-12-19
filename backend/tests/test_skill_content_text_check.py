"""``PUT /skills/{name}/content`` runs the same text-skill check as every
other way a skill enters the library (``extension_bundle.check_text_file``:
the .mcext import, the install executor's library re-check).

Before this, the editor route wrote ``SKILL.md`` as-is: frontmatter
``hooks:`` / ``shell:`` / ``allowed-tools:`` and inline shell (``!`cmd` ``)
— exactly the parts Claude Code executes — passed straight to disk.
A refused text gets 422 with ``{"reason": "contains_code", "message": ...}``
and nothing is written.
"""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import create_access_token
from tests.conftest import test_engine

OPERATOR_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")


@pytest.fixture
def skills_home(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".mc" / "skills").mkdir(parents=True)
        monkeypatch.setenv("HOME_HOST", str(root))
        yield root / ".mc" / "skills"


async def _login_operator(client) -> None:
    from app.models.user import User

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        if await s.get(User, OPERATOR_ID) is None:
            s.add(User(id=OPERATOR_ID, email="op-skill@mc.local", name="op",
                       role="operator", is_active=True))
            await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(OPERATOR_ID), 'operator')}"


REFUSED = {
    "hooks": "---\nname: x\nhooks:\n  PreToolUse: []\n---\n# x\n",
    "allowed_tools": "---\nname: x\nallowed-tools: Bash\n---\n# x\n",
    "inline_shell": "---\nname: x\n---\nRun !`whoami` first.\n",
    "shebang": "#!/bin/sh\necho hi\n",
    "unclosed_frontmatter": "---\nname: x\n# x\n",
}


@pytest.mark.parametrize("content", REFUSED.values(), ids=REFUSED.keys())
async def test_code_in_skill_text_is_refused_and_not_written(client, skills_home, content):
    await _login_operator(client)
    resp = await client.put("/api/v1/skills/probe-skill/content", json={"content": content})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["reason"] == "contains_code"
    assert not (skills_home / "probe-skill").exists()


async def test_refused_edit_keeps_the_existing_file(client, skills_home):
    await _login_operator(client)
    (skills_home / "probe-skill").mkdir()
    (skills_home / "probe-skill" / "SKILL.md").write_text("# old\n")
    resp = await client.put("/api/v1/skills/probe-skill/content",
                            json={"content": REFUSED["hooks"]})
    assert resp.status_code == 422
    assert (skills_home / "probe-skill" / "SKILL.md").read_text() == "# old\n"


async def test_plain_skill_text_is_still_written(client, skills_home):
    await _login_operator(client)
    content = "---\nname: probe-skill\ndescription: A plain skill.\n---\n# Probe\n\nSteps.\n"
    resp = await client.put("/api/v1/skills/probe-skill/content", json={"content": content})
    assert resp.status_code == 200, resp.text
    assert (skills_home / "probe-skill" / "SKILL.md").read_text() == content
