"""ADR-121, P6 step 1: a chat with a place of its own finds its place, and
nothing of its agent's reaches it, or the other way round.

- seam A: ``chat_place.place_of`` / ``program_for`` give the place's stand-in;
  the readers (transport, sessions folder, attachments shelf, state file) ask
  it for its ``place_id`` first;
- the one door: a transport into a place is built by ``place_transport``
  only, and only while the place is held;
- the walls: an agent's token, files, journals and switch never reach a
  place's chat;
- an agent's chat asks the database exactly as before.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib

import json
import os
import re
import uuid
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatSession
from app.services import acp_chat_transport, agent_chat_input, chat_journals, chat_messages, chat_place, chat_record, places
from app.services.acp_chat_transport import DockerCtlTransport, PlaceNotHeldError, transport_for
from app.services.chat_attachment_shelf import Shelf, shelf_of
from app.services.chat_record_import import agent_snapshot
from tests.test_chat_core_write import _db

APP = Path(__file__).resolve().parents[1] / "app"


class _Admin:
    role = "admin"
    id = None
    is_active = True


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "places"
    monkeypatch.setattr(places, "place_root", lambda: folder)
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    return folder


@pytest.fixture
async def world(make_agent, root):
    """An omp agent with its own chat and a further one, and a chat begun on
    it that has a place of its own."""
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    async with _db() as s:
        own = Chat(title="own", harness="omp", legacy_agent_id=agent.id, agent_default=True)
        more = Chat(title="more", harness="omp", legacy_agent_id=agent.id, native_session_id="s-more")
        place = ChatPlace()
        s.add_all([own, more, place])
        await s.commit()
        placed = Chat(title="placed", harness="omp", legacy_agent_id=agent.id, place_id=place.id,
                      native_session_id="s-placed")
        s.add(placed)
        await s.commit()
    return agent, own, more, placed, place


# ── seam A ───────────────────────────────────────────────────────────────


async def test_place_of_gives_the_place_and_its_daemons_own_session(world):
    agent, _own, _more, placed, place = world
    async with _db() as s:
        found = await chat_place.place_of(s, _Admin(), placed.id)
    assert found.place_id == place.id
    # The place's chat is its daemon's default session: no chatId, which is
    # also the session ``places.daemon_state`` asks whether it is busy.
    assert found.further is None and found.chat_kw == {}
    program = found.agent
    assert program.place_id == place.id and program.place_chat_id == placed.id
    assert program.slug == f"place:{place.id}" and program.slug != agent.slug
    assert program.sealed is False and program.id == agent.id  # files a message names stay the agent's


async def test_an_agent_chat_is_found_as_before(world):
    agent, _own, more, *_ = world
    async with _db() as s:
        found = await chat_place.place_of(s, _Admin(), more.id)
    assert found.place_id is None and found.further == str(more.id) and found.agent.id == agent.id


async def test_an_agent_chat_asks_the_database_as_often_as_before(world):
    """Measured on the commit before this one with the same steps: 3 questions."""
    _agent, _own, more, *_ = world
    async with _db() as s:
        seen: list[str] = []
        listener = lambda conn, cur, statement, *a: seen.append(statement)  # noqa: E731
        event.listen(s.bind.sync_engine, "before_cursor_execute", listener)
        try:
            await chat_place.place_of(s, _Admin(), more.id)
        finally:
            event.remove(s.bind.sync_engine, "before_cursor_execute", listener)
    assert len(seen) == 3, seen
    assert not any("places" in q.split("FROM", 1)[-1] for q in seen)


async def test_a_snapshot_keeps_the_place(world):
    *_, placed, place = world
    snap = agent_snapshot(chat_place.program_for(placed))
    assert snap.place_id == place.id and snap.place_chat_id == placed.id


async def test_the_readers_find_the_places_folders(world, root, monkeypatch):
    *_, placed, place = world
    program = chat_place.program_for(placed)
    from app.services.omp_chat import resolve_transcript_dir

    # Its image runs the chat daemon whatever the agents' default driver is.
    monkeypatch.setattr(acp_chat_transport, "omp_driver_for", lambda _h: "tui")
    assert acp_chat_transport.headless_chat_kind(program) == "acp-docker"
    assert resolve_transcript_dir(program) == root / str(place.id) / "omp"
    assert shelf_of(program) == Shelf(root / str(place.id) / "work" / "attachments", PurePosixPath("/workspace/attachments"))
    # A place holds one chat, in its daemon's own session: what the place
    # writes as a "further chat" state is nobody's.
    mirror = root / str(place.id) / "omp" / "--workspace--" / ".mc" / "chats" / str(placed.id)
    mirror.mkdir(parents=True)
    (mirror / "acp-chat-state.json").write_text(json.dumps({"busy": False}))
    assert acp_chat_transport.read_further_chat_state(program, str(placed.id)) is None


async def test_a_places_state_file_is_read_without_following_a_link(world, root, tmp_path):
    *_, placed, place = world
    program = chat_place.program_for(placed)
    cwd = root / str(place.id) / "omp" / "--workspace--"
    cwd.mkdir(parents=True)
    elsewhere = tmp_path / "another-place-state.json"
    elsewhere.write_text(json.dumps({"busy": True, "secret": "not yours"}))
    os.symlink(elsewhere, cwd / "acp-chat-state.json")
    assert acp_chat_transport.read_acp_chat_state(program) is None
    (cwd / "acp-chat-state.json").unlink()
    (cwd / "acp-chat-state.json").write_text(json.dumps({"busy": False}))
    assert acp_chat_transport.read_acp_chat_state(program) == {"busy": False}


# ── the one door ─────────────────────────────────────────────────────────


async def test_a_place_is_reached_only_while_it_is_held(world):
    *_, placed, place = world
    program = chat_place.program_for(placed)
    for build in (lambda: transport_for(program), lambda: DockerCtlTransport.for_agent(program),
                  lambda: DockerCtlTransport.for_agent(program, str(placed.id))):
        with pytest.raises(PlaceNotHeldError):
            build()
    with chat_place._holding(place.id):
        for transport in (transport_for(program), DockerCtlTransport.for_agent(program, str(placed.id))):
            assert transport._container == f"mc-place-{place.id}"
            assert transport._chat_id is None  # the daemon's own session
        with pytest.raises(agent_chat_input.InputNotSupportedError):
            transport_for(program, chat_id=str(uuid.uuid4()))  # a place holds one chat
    with pytest.raises(PlaceNotHeldError):
        transport_for(program)  # let go with the block


async def test_a_task_begun_inside_the_hold_is_not_held_after_it(world):
    """A task copies the context it was made in: the hold must still end
    with the block, not with the task."""
    *_, placed, place = world
    program = chat_place.program_for(placed)
    go_on = asyncio.Event()

    async def later():
        await go_on.wait()
        return transport_for(program)

    with chat_place._holding(place.id):
        task = asyncio.create_task(later())
        await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(PlaceNotHeldError):
        await task


async def test_a_transport_kept_past_the_hold_sends_nothing(world, monkeypatch):
    *_, placed, place = world
    program = chat_place.program_for(placed)
    sent = []

    async def exec_(*argv, **_kw):
        sent.append(argv)
        raise AssertionError("docker exec ran")

    monkeypatch.setattr(acp_chat_transport.asyncio, "create_subprocess_exec", exec_)
    with chat_place._holding(place.id):
        kept = transport_for(program)
        assert f"mc-place-{place.id}" in kept._argv("state", None)  # built while held
    with pytest.raises(PlaceNotHeldError):
        await kept.state()
    with pytest.raises(PlaceNotHeldError):
        kept._argv("state", None)
    assert sent == []
    # An agent's transport is untouched by any of it.
    assert "mc-agent-agent-x" in DockerCtlTransport("agent-x")._argv("state", None)


async def test_two_places_are_never_mixed_up(world):
    *_, placed, place = world
    async with _db() as s:
        other = ChatPlace()
        s.add(other)
        await s.commit()
        second = Chat(title="second", harness="omp", place_id=other.id)
        s.add(second)
        await s.commit()
    with chat_place._holding(other.id):
        with pytest.raises(PlaceNotHeldError):
            transport_for(chat_place.program_for(placed))
        assert transport_for(chat_place.program_for(second))._container == f"mc-place-{other.id}"


async def test_an_agents_transport_is_built_as_before(world):
    agent, *_ = world
    assert transport_for(agent)._container == "mc-agent-omp-a"
    further = DockerCtlTransport.for_agent(agent, "c-1")
    assert (further._container, further._chat_id) == ("mc-agent-omp-a", "c-1")


def test_nothing_else_builds_a_transport_into_a_place():
    """``container=`` names a container instead of an agent: only the one
    builder (chat path) and the manager's own busy look may do that, and
    only ``places.PREFIX`` spells a place's container."""
    builders, prefixes = set(), set()
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(APP).as_posix()
        if re.search(r"DockerCtlTransport\([^)]*container\s*=", text, re.S) or re.search(
                r"class \w+\(DockerCtlTransport\)", text):
            builders.add(rel)
        if re.search(r"""f?["']mc-place-["'{]""", text):
            prefixes.add(rel)
    assert builders == {"services/chat_place.py", "services/places.py"}, builders
    assert prefixes == {"services/places.py"}, prefixes


# ── the walls ────────────────────────────────────────────────────────────


async def test_an_agents_token_owns_no_place_chat(world):
    agent, _own, more, placed, place = world
    from app.routers.chat_record import _own_chat

    async with _db() as s:
        assert (await _own_chat(s, agent, more.id)).id == more.id
        with pytest.raises(HTTPException) as no:
            await _own_chat(s, agent, placed.id)
        assert no.value.status_code == 404
        assert (await _own_chat(s, await s.get(ChatPlace, place.id), placed.id)).id == placed.id


async def test_an_agents_session_never_belongs_to_a_place_chat(world):
    agent, own, _more, placed, _place = world
    async with _db() as s:
        s.add(ChatSession(chat_id=placed.id, native_session_id="s-recorded", harness="omp"))
        await s.commit()
        assert await chat_record.pinned_chat_id(s, agent.id, "s-placed") is None
        assert await chat_record.pinned_chat_id(s, agent.id, "s-recorded") is None
        assert (await chat_record.chat_for_native(s, agent, "s-placed")).id == own.id


async def test_session_rows_never_move_between_an_agent_and_a_place(world):
    agent, _own, more, placed, _place = world
    async with _db() as s:
        s.add_all([ChatSession(chat_id=placed.id, native_session_id="s-same", harness="omp"),
                   ChatSession(chat_id=more.id, native_session_id="s-same", harness="omp")])
        await s.commit()
        mine, strays = await chat_record._rows_of(s, await s.get(Chat, more.id), "s-same")
        assert mine is not None and strays == []
        mine, strays = await chat_record._rows_of(s, await s.get(Chat, placed.id), "s-same")
        assert mine is not None and mine.chat_id == placed.id and strays == []


async def test_a_journal_of_the_agent_naming_a_place_chat_binds_nothing(world, tmp_path, monkeypatch):
    async def never_read(*_a, **_k):
        return False

    # Whether the core read it already asks the shadow too (Postgres only).
    monkeypatch.setattr(chat_journals, "_is_read", never_read)
    agent, own, _more, _placed, _place = world
    async with _db() as s:
        fresh = ChatPlace()
        s.add(fresh)
        await s.commit()
        placed = Chat(title="no session yet", harness="omp", legacy_agent_id=agent.id, place_id=fresh.id)
        s.add(placed)
        await s.commit()
    folder = tmp_path / "agent-journal"
    folder.mkdir()
    path = folder / "s-hostile.jsonl"
    path.write_text(json.dumps({"n": 1, "type": "opened", "chat": str(placed.id), "at": "2026-12-26T10:00:00.000Z"}) + "\n")
    async with _db() as s:
        found = await chat_journals.whose(s, agent.id, path, root=folder)
    assert found.chat == own.id and not found.waits


async def test_an_agent_cannot_name_a_place_chat_as_its_further_chat(world):
    from app.services import acp_chat_chats

    agent, *_rest = world
    placed = _rest[2]
    async with _db() as s:
        with pytest.raises(acp_chat_chats.ChatNotFoundError):
            await acp_chat_chats.resolve_chat(s, _Admin(), agent, placed.id)


async def test_a_place_chat_is_its_own_never_the_agents_default(world):
    agent, own, _more, placed, _place = world
    program = chat_place.program_for(placed)
    async with _db() as s:
        assert await chat_messages._chat_of(s, program, None) == placed.id
        assert await chat_messages._chat_of(s, agent, None) == own.id


async def test_a_place_gets_no_word_of_its_agents_task_run(world, monkeypatch):
    from app import database
    from app.services import chat_run_context

    async def busy(_s, _agent, **_kw):
        return "the agent's own task runs"

    monkeypatch.setattr(database, "async_session_maker", _db)
    monkeypatch.setattr(chat_run_context, "run_context", busy)
    agent, *_rest = world
    assert await chat_messages._run_context(agent) == "the agent's own task runs"
    assert await chat_messages._run_context(chat_place.program_for(_rest[2])) is None


async def test_a_message_to_a_place_is_no_anchor_of_its_agents_chat(world, monkeypatch):
    agent, *_rest = world
    program = chat_place.program_for(_rest[2])

    class Fake:
        async def prompt(self, text, **_kw):
            return {"ok": True}

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda *_a, **_k: Fake())
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: {})
    agent_chat_input.pop_last_sent(str(agent.id))
    await agent_chat_input.send_text(program, "for the place", stored=True)
    assert agent_chat_input.pop_last_sent(str(agent.id)) is None
    await agent_chat_input.send_text(agent, "for the agent", stored=True)
    assert agent_chat_input.pop_last_sent(str(agent.id)) == "for the agent"


async def test_the_switch_driver_holds_nothing_of_a_place(world):
    from app.services import chat_switch
    from app.services.acp_chat_chats import OmpChatDriver

    *_, placed, _place = world
    program, driver = chat_place.program_for(placed), OmpChatDriver()
    for call in (driver.stop_turn(program, placed), driver.set_model(program, placed, "m"),
                 driver.start(program, placed, {"to": {"harness": "omp"}})):
        with pytest.raises(chat_switch.DriverUnavailable, match="in_a_place"):
            await call
    assert driver._held == {}


async def test_a_place_chat_is_never_handed_to_todays_writers(world, monkeypatch):
    from app import database
    from app.services.chat_core import handover

    monkeypatch.setattr(database, "async_session_maker", _db)
    *_, placed, _place = world
    with pytest.raises(handover.CannotMove) as no:
        await handover.take_back(placed.id)
    assert no.value.reason == "in_a_place"


async def test_a_place_chat_lists_no_folder_of_its_agent(world, tmp_path):
    from app.routers.chat_files import chat_folders, listing_root

    agent, *_rest = world
    placed = _rest[2]
    (tmp_path / "agent-ws").mkdir()
    async with _db() as s:
        row = await s.get(Chat, placed.id)
        row.workspace_path = str(tmp_path / "agent-ws")
        folders = await chat_folders(row, chat_place.program_for(row), s)
    assert listing_root(folders) is None and folders.root is None


async def test_an_agents_install_request_cannot_land_in_a_place_chat():
    source = (APP / "routers" / "install_requests.py").read_text(encoding="utf-8")
    assert "chat.legacy_agent_id != requester.id or chat.place_id is not None" in source


# ── a place's journals ───────────────────────────────────────────────────


def _journal(root: Path, place: ChatPlace, native: str) -> Path:
    folder = root / str(place.id) / "omp" / "--workspace--" / ".mc" / "journal"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{native}.jsonl"
    path.write_text(json.dumps({"n": 1, "type": "opened", "at": "2026-12-26T10:00:00.000Z", "copy": None}) + "\n")
    return path


async def test_a_places_journals_are_its_chats(world, root, monkeypatch):
    from app import database

    monkeypatch.setattr(database, "async_session_maker", _db)
    agent, own, _more, placed, place = world
    path = _journal(root, place, "s-placed")
    found, unseen = await chat_journals.look()
    mine = [src for src in found if src.path == path]
    assert len(mine) == 1 and unseen == []
    (src,) = mine
    assert src.name == f"place-{place.id}:s-placed" and src.root == root / str(place.id) / "omp"
    async with _db() as s:
        assert await src.bind(s) == placed.id
    # What the journal says about its chat binds nothing: it is the place's.
    path.write_text(json.dumps({"n": 1, "type": "opened", "chat": str(own.id), "at": "2026-12-26T10:00:00.000Z"}) + "\n")
    async with _db() as s:
        assert await src.bind(s) == placed.id
    file = await chat_journals.open_file_of(placed.id, "s-placed")
    assert file is not None and file.path == path.with_name("s-placed.open.json")


async def test_a_linked_journal_of_a_place_is_not_read(world, root, tmp_path, monkeypatch):
    from app import database

    monkeypatch.setattr(database, "async_session_maker", _db)
    *_, place = world
    real = _journal(tmp_path / "elsewhere", place, "s-other")
    folder = root / str(place.id) / "omp" / "--workspace--" / ".mc" / "journal"
    folder.mkdir(parents=True)
    os.symlink(real, folder / "s-linked.jsonl")
    linked_dir = root / str(place.id) / "omp" / "--linked--"
    os.symlink(real.parent.parent.parent, linked_dir)
    found, _unseen = await chat_journals.look()
    assert not [src for src in found if str(place.id) in src.name], [src.path for src in found]


async def test_the_list_finds_a_places_half_written_answer_in_its_place(world, root):
    agent, *_rest = world
    placed, place = _rest[2], _rest[3]
    path = _journal(root, place, "s-placed")
    async with _db() as s:
        files = await chat_journals.open_files_for(s, [(placed.id, agent.id, "s-placed", place.id)])
    assert files[placed.id].path == path.with_name("s-placed.open.json")


# ── what reads by agent leaves a place chat alone ─────────────────────────


async def test_a_viewed_place_chat_is_not_followed_by_agent(world, monkeypatch):
    from app.services import acp_chat_chats
    from app.services.chat_record_follow import FOLLOWER

    followed = []
    monkeypatch.setattr(FOLLOWER, "follow", lambda agent, chat_id: followed.append(chat_id))
    _agent, _own, more, placed, _place = world
    async with _db() as s:
        await acp_chat_chats.follow_viewed_chat(s, await s.get(Chat, placed.id))
        await acp_chat_chats.follow_viewed_chat(s, await s.get(Chat, more.id))
    assert followed == [more.id]


async def test_todays_live_readers_never_take_a_place_chat(world, monkeypatch):
    from app import database
    from app.services.chat_core.stream import _LiveSource
    from app.services.chat_live import LIVE, _ChatGone

    monkeypatch.setattr(database, "async_session_maker", _db)
    acquired = []

    async def acquire(key, *_a):
        acquired.append(key)

    monkeypatch.setattr(LIVE, "acquire", acquire)
    agent, _own, more, placed, _place = world
    await _LiveSource(placed.id)._keep(_Admin())
    assert acquired == []
    await _LiveSource(more.id)._keep(_Admin())
    assert acquired == [str(more.id)], "the agent's further chat still is"
    monkeypatch.setattr(LIVE, "_new_session", _db)
    from app.services.transcript_adapters import adapter_for

    with pytest.raises(_ChatGone):
        await LIVE._resolve(str(placed.id), agent, adapter_for(agent), None)


async def test_the_old_stream_of_further_chats_refuses_a_place_chat(world):
    from app.routers.chat_record import stream_record_chat

    *_, placed, _place = world
    async with _db() as s:
        with pytest.raises(HTTPException) as no:
            await stream_record_chat(placed.id, SimpleNamespace(url=SimpleNamespace(path="/stream")), _Admin(), s)
    assert no.value.status_code == 404


async def test_voice_and_the_right_hand_do_not_reach_a_place_by_its_agent(world):
    from app.routers.voice_live import _call_chat_id
    from app.services.request_kinds.right_hand import _chat_and_place

    agent, _own, more, placed, _place = world
    async with _db() as s:
        assert await _call_chat_id(s, _Admin(), agent, more.id) == more.id
        with pytest.raises(HTTPException):
            await _call_chat_id(s, _Admin(), agent, placed.id)
        chat, reached = await _chat_and_place(s, placed.id)
        assert chat.id == placed.id and reached is None
        assert (await _chat_and_place(s, more.id))[1].id == agent.id


async def test_a_place_chat_begins_with_its_daemons_own_settings(world, root):
    from app.services.chat_core import read

    *_, placed, place = world
    cwd = root / str(place.id) / "omp" / "--workspace--"
    cwd.mkdir(parents=True)

    def modes(*values: str) -> list:
        return [{"id": "mode", "currentValue": values[0], "options": [{"value": v, "name": v} for v in values]}]

    async def begins(said: dict):
        (cwd / "acp-chat-state.json").write_text(json.dumps(said))
        async with _db() as s:
            return await read._begins_with(s, await s.get(Chat, placed.id))

    own = await begins({"configOptions": modes("plan", "build"), "newChat": modes("ask", "tell")})
    assert own == await begins({"configOptions": modes("plan", "build")})
    assert own != await begins({"configOptions": modes("ask", "tell")})


# ── pictures of a place chat ─────────────────────────────────────────────


def _picture(colour=(40, 40, 40)) -> tuple[bytes, str]:
    from tests.test_chat_media import _png

    raw = _png(colour=colour)
    return raw, hashlib.sha256(raw).hexdigest()


async def test_a_place_chats_pictures_are_its_own(world, root, tmp_path, monkeypatch):
    """A picture is handed out by its hash from the store of its key: the
    place has its own, so it never names one of its agent's other chats,
    nor the other way round."""
    from app.services import chat_media

    monkeypatch.setattr(chat_media.settings, "chat_media_root", tmp_path / "chat-media")
    agent, *_, placed, place = world
    raw, sha = _picture()
    agents = chat_media.context_for(agent, tmp_path / "agent" / "s.jsonl")
    assert agents.from_claude_blocks([{"source": {"type": "base64", "data": base64.b64encode(raw).decode()}}])
    session = root / str(place.id) / "omp" / "--workspace--" / "s.jsonl"
    (session.parent / "media").mkdir(parents=True)
    ref = [{"sha256": sha, "mimeType": "image/png"}]
    mine = chat_media.context_for(chat_place.program_for(placed), session)
    assert mine.agent_key == str(place.id)
    assert mine.from_refs(ref) == [], "the agent's picture is not the place's"
    (session.parent / "media" / f"{sha}.png").write_bytes(raw)
    assert [r["id"] for r in mine.from_refs(ref)] == [sha]
    other, other_sha = _picture((200, 10, 10))
    assert mine.from_claude_blocks([{"source": {"type": "base64", "data": base64.b64encode(other).decode()}}])
    assert chat_media.open_variant(str(agent.id), other_sha, "thumb") is None


async def test_a_place_picture_is_read_without_following_a_link(world, root, tmp_path, monkeypatch):
    from app.services import chat_media

    monkeypatch.setattr(chat_media.settings, "chat_media_root", tmp_path / "chat-media")
    *_, placed, place = world
    raw, sha = _picture()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "media").mkdir(parents=True)
    (elsewhere / "media" / f"{sha}.png").write_bytes(raw)
    session = root / str(place.id) / "omp" / "--workspace--" / "deep" / "s.jsonl"
    session.parent.parent.mkdir(parents=True)
    session.parent.symlink_to(elsewhere)  # a folder above the media folder is a link
    mine = chat_media.context_for(chat_place.program_for(placed), session)
    assert mine.from_refs([{"sha256": sha, "mimeType": "image/png"}]) == []


async def test_a_places_pictures_live_while_the_place_does(world, tmp_path, monkeypatch):
    from app.services import chat_media

    monkeypatch.setattr(chat_media.settings, "chat_media_root", tmp_path / "chat-media")
    *_, place = world
    gone = str(uuid.uuid4())
    for key in (str(place.id), gone):
        assert chat_media.ingest_bytes(key, _picture()[0])
    async with _db() as s:
        await chat_record._settle_picture_marks(s, None)
    marked = {k for k in (str(place.id), gone) if (tmp_path / "chat-media" / k / chat_media._DELETED_MARK).exists()}
    assert marked == {gone}


async def test_a_place_that_could_not_be_looked_at_leaves_its_journals_unknown(world, root, monkeypatch):
    """Unknown is not "there was none": what stands in such a journal must not
    pass as new. Names are taken apart at the first colon, and a session's own
    name may have one."""
    from app import database
    from app.services.chat_core import words

    monkeypatch.setattr(database, "async_session_maker", _db)
    agent, _own, _more, _placed, place = world
    can = chat_journals._can_look
    monkeypatch.setattr(chat_journals, "_can_look", lambda a: a.place_id is None and can(a))
    _found, unseen = await chat_journals.look()
    assert f"place-{place.id}:*" in unseen
    there = {name: None for name in unseen}
    assert words._of(there, f"place-{place.id}:a:b") is None
    assert words._of(there, f"place-{uuid.uuid4()}:a:b") is words._NOT_THERE
