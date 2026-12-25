"""Journal reads never follow a link: every path below the agent's folder is
opened part by part with O_NOFOLLOW, and nothing that is not a regular file is
read. A refused file is treated like a missing one."""
from __future__ import annotations

import asyncio
import os

import pytest

from app import database
from app.config import settings
from app.services import omp_chat
from app.services.chat_core import ingest
from tests.chat_journal_kit import Journal, core_chat, entries, from_before, source, to_end, words_kept  # noqa: F401
from tests.test_chat_core_write import _db


@pytest.fixture(autouse=True)
def mode_on(monkeypatch, from_before):  # noqa: F811
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)


async def test_a_journal_that_is_a_link_to_another_chats_is_not_read(tmp_path):
    root = tmp_path
    journal_dir = root / "--workspace--" / ".mc" / "journal"
    real = Journal(journal_dir, native="s-real").open()
    real.say("msg:m1", "hello")
    linked = journal_dir / "s-linked.jsonl"
    os.symlink(real.path, linked)

    assert omp_chat.journal_files(root) == [real.path]

    chat = await core_chat("s-linked")
    await words_kept()
    with pytest.raises(FileNotFoundError):
        await asyncio.wait_for(ingest.ingest(source(linked, chat.id, root=root)), timeout=2)
    assert await entries(chat.id) == []


async def test_a_folder_on_the_way_that_is_a_link_is_not_followed(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere" / ".mc" / "journal"
    real = Journal(elsewhere, native="s-real").open()
    real.say("msg:m1", "hello")
    (root / "--workspace--").mkdir()
    os.symlink(tmp_path / "elsewhere" / ".mc", root / "--workspace--" / ".mc")

    assert omp_chat.journal_files(root) == []

    chat = await core_chat("s-real")
    await words_kept()
    path = root / "--workspace--" / ".mc" / "journal" / "s-real.jsonl"
    with pytest.raises(FileNotFoundError):
        await asyncio.wait_for(ingest.ingest(source(path, chat.id, root=root)), timeout=2)
    assert await entries(chat.id) == []


async def test_a_named_pipe_instead_of_a_journal_returns_and_is_refused(tmp_path):
    root = tmp_path
    folder = root / "--workspace--" / ".mc" / "journal"
    folder.mkdir(parents=True)
    path = folder / "s-pipe.jsonl"
    os.mkfifo(path)

    chat = await core_chat("s-pipe")
    await words_kept()
    with pytest.raises(FileNotFoundError):
        await asyncio.wait_for(ingest.ingest(source(path, chat.id, root=root)), timeout=2)
    assert await entries(chat.id) == []


async def test_a_normal_journal_is_still_read(tmp_path):
    root = tmp_path
    journal = Journal(root / "--workspace--" / ".mc" / "journal").open()
    journal.write(journal.say("msg:m1", "hello"))

    chat = await core_chat(journal.native)
    await to_end(source(journal, chat.id, root=root))
    assert [e["event"]["text"] for e in await entries(chat.id) if e["event"]["kind"] == "message"] == ["hello"]


async def test_a_big_session_file_is_not_read_whole_for_its_header(tmp_path):
    path = tmp_path / "2026_s-big.jsonl"
    with open(path, "wb") as fh:
        fh.write(b'{"type": "session", "id": "s-big"}\n')
        fh.truncate(8 * 1024 ** 3)  # sparse: reading it whole would need 8 GB
    assert omp_chat._session_header(path)["id"] == "s-big"


async def test_an_agents_folder_that_is_itself_a_link_still_counts(tmp_path):
    """MC chose that folder; only what lies below it is the container's."""
    real = tmp_path / "real"
    journal = Journal(real / "--workspace--" / ".mc" / "journal").open()
    os.symlink(real, tmp_path / "root")
    assert [p.name for p in omp_chat.journal_files(tmp_path / "root")] == [journal.path.name]
