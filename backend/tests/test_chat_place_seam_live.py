"""ADR-121, P6 step 1: the chat list's live line reads a chat with a place of
its own from that place's folder, never from its agent's (a decoy of the same
session name lies there)."""
from __future__ import annotations

from app.config import settings
from app.models.chat_place import ChatPlace
from app.services import places
from tests.chat_journal_kit import source, to_end
from tests.test_chat_core_glance import URL, _tool
from tests.test_chat_core_read import _user, wired  # noqa: F401 — fixture used by name
from tests.test_chat_core_state import Live, _db, _open_state, core_chat, mode_on  # noqa: F401 — fixtures used by name
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name


async def test_the_live_line_of_a_place_chat_comes_from_its_place(flag_on, mode_on, host_home, wired, client,  # noqa: F811
                                                                  make_agent, monkeypatch, tmp_path):
    monkeypatch.setattr(places, "place_root", lambda: tmp_path / "places")
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    async with _db() as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
    j = Live(tmp_path / "places" / str(place.id) / "omp" / "--workspace--" / ".mc" / "journal")
    j.open()
    chat = await core_chat(j.native, legacy_agent_id=agent.id, place_id=place.id, harness="omp")
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"))
    await to_end(source(j, chat.id))
    _open_state(j, tools=_tool("read", input={"path": "/workspace/in-the-place.txt"}))
    decoy = Live(host_home / ".mc" / "agents" / "omp-a" / "omp-sessions" / "--workspace--" / ".mc" / "journal", j.native)
    decoy.open()
    _open_state(decoy, tools=_tool("read", input={"path": "/workspace/the-agents.txt"}))
    assert settings.chat_core_mode == "on"
    _u, auth = await _user()
    got = (await client.get(URL, headers=auth)).json()["chats"]
    (line,) = [c for c in got if c["chatId"] == str(chat.id)]
    assert line["step"] == {"kind": "read", "target": "in-the-place.txt"}


async def test_the_live_line_of_a_place_chat_whose_agent_is_gone(flag_on, mode_on, host_home, wired, client,  # noqa: F811
                                                                  monkeypatch, tmp_path):
    """Its agent was deleted (``legacy_agent_id`` NULL): its step still shows."""
    monkeypatch.setattr(places, "place_root", lambda: tmp_path / "places")
    async with _db() as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
    j = Live(tmp_path / "places" / str(place.id) / "omp" / "--workspace--" / ".mc" / "journal")
    j.open()
    chat = await core_chat(j.native, legacy_agent_id=None, place_id=place.id, harness="omp")
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"))
    await to_end(source(j, chat.id))
    _open_state(j, tools=_tool("read", input={"path": "/workspace/in-the-place.txt"}))
    _u, auth = await _user()
    got = (await client.get(URL, headers=auth)).json()["chats"]
    (line,) = [c for c in got if c["chatId"] == str(chat.id)]
    assert line["agentId"] is None and line["step"] == {"kind": "read", "target": "in-the-place.txt"}


async def test_the_open_file_of_a_place_chat_whose_agent_is_gone(flag_on, mode_on, host_home, wired,  # noqa: F811
                                                                 monkeypatch, tmp_path):
    from app.services import chat_journals

    monkeypatch.setattr(places, "place_root", lambda: tmp_path / "places")
    async with _db() as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
    j = Live(tmp_path / "places" / str(place.id) / "omp" / "--workspace--" / ".mc" / "journal")
    j.open()
    chat = await core_chat(j.native, legacy_agent_id=None, place_id=place.id, harness="omp")
    found = await chat_journals.open_file_of(chat.id, j.native)
    assert found is not None and str(tmp_path / "places" / str(place.id)) in str(found.path)
