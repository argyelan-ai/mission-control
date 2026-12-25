"""The chat list's live line: what each chat of a person does right now
(``GET /api/v1/chat-record/chats/live``).

It says only what the journals say: the state document decides whether a chat
works or waits, the running part in the open file says which step. Nothing is
estimated, and no word of a command ever leaves the server.
"""
from __future__ import annotations

import json
import uuid

import pytest

from app.config import settings
from app.models.chat_record import Chat
from app.services.chat_core import glance, live, state
from tests.chat_journal_kit import source, to_end
from tests.test_chat_core_read import _row, _user, wired  # noqa: F401 — fixture used by name
from tests.test_chat_core_state import (  # noqa: F401 — fixtures used by name
    Live,
    _db,
    _open_state,
    _start,
    growing,
    mode_on,
)
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on")]

URL = "/api/v1/chat-record/chats/live"
TS = 1_797_940_000_001


def _tool(kind: str, **data) -> dict:
    return {"c1": {"key": "tool:t1:c1", "ts": TS, "data": {"status": "running", "kind": kind, "name": "x", **data}}}


async def _ask(client, auth=None) -> dict:
    if auth is None:
        _u, auth = await _user()
    r = await client.get(URL, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


async def _only(client) -> dict:
    found = (await _ask(client))["chats"]
    assert len(found) == 1, found
    return found[0]


async def test_a_running_read_names_the_file_by_its_last_part(growing, client):
    j, chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/data/in/prices.csv"}))
    got = await _only(client)
    assert got["chatId"] == str(chat.id) and isinstance(got["main"], bool)
    assert (got["working"], got["waiting"], got["step"]) == (True, False, {"kind": "read", "target": "prices.csv"})
    assert got["agentId"]


async def test_the_steps_are_the_chains_own_kinds(growing, client):
    j, _chat = growing
    for tool, want in [
        (_tool("edit", locations=["/w/src/app.py"], input={"path": "/w/other.py"}), ("edit", "app.py")),
        (_tool("delete", locations=["C:\\w\\old.txt"]), ("delete", "old.txt")),
        (_tool("move", input={"path": "/w/a/b.txt"}), ("move", "b.txt")),
        (_tool("search", input={"pattern": "TOKEN=abc"}), ("search", None)),
        (_tool("fetch", input={"url": "https://x.test/?k=1"}), ("fetch", None)),
        (_tool("think"), ("other", None)),
        (_tool("nonsense"), ("other", None)),
        (_tool("execute", input={"command": "curl -H 'Authorization: Bearer abc123' x"}), ("execute", None)),
        (_tool("read", helpers=[{"id": "h1", "status": "running"}], input={"path": "/a/b"}), ("agent", None)),
    ]:
        _open_state(j, tools=tool)
        got = await _only(client)
        assert (got["step"]["kind"], got["step"]["target"]) == want, tool


async def test_no_word_of_a_command_leaves_the_server(growing, client):
    j, _chat = growing
    _open_state(j, tools=_tool("execute", input={"command": "mysql -pSUPERSECRET db", "cwd": "/home/x"}, title="mysql -pSUPERSECRET"))
    _u, auth = await _user()
    body = (await client.get(URL, headers=auth)).text
    assert "SUPERSECRET" not in body and "mysql" not in body


async def test_a_long_name_is_cut_with_an_ellipsis(growing, client):
    j, _chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/d/" + "n" * 300 + ".csv"}))
    target = (await _only(client))["step"]["target"]
    assert len(target) <= glance.NAME_CHARS and target.endswith("\u2026")


async def test_thinking_and_writing_the_answer_are_steps_too(growing, client):
    j, _chat = growing
    _open_state(j, thought="hm")
    assert (await _only(client))["step"] == {"kind": "think", "target": None}
    _open_state(j, text="Half of the ans")
    assert (await _only(client))["step"] == {"kind": "say", "target": None}


async def test_the_newest_part_decides_so_nothing_is_guessed(growing, client):
    """A finished step is not "what runs now": with it the newest, nothing is known."""
    j, _chat = growing
    done = {"c1": {"key": "tool:t1:c1", "ts": TS + 5, "data": {"status": "done", "kind": "read", "input": {"path": "/a/b.txt"}}}}
    _open_state(j, thought="old thought", tools=done)
    got = await _only(client)
    assert got["working"] is True and got["step"] is None


async def test_working_without_an_open_file_has_no_step(growing, client):
    got = await _only(client)
    assert (got["working"], got["step"]) == (True, None)


async def test_a_part_of_another_turn_is_not_this_chats_step(growing, client):
    j, _chat = growing
    other = {"c1": {"key": "tool:t0:c1", "ts": TS, "data": {"status": "running", "kind": "read", "input": {"path": "/a/old.txt"}}}}
    _open_state(j, tools=other)
    assert (await _only(client))["step"] is None


async def test_waiting_for_you_wins_over_any_step(growing, client):
    j, _chat = growing
    j.write(j.line("request_opened", key="req:1", turn="t1", request="question", data={}))
    await to_end(source(j, _chat.id))
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))
    got = await _only(client)
    assert (got["waiting"], got["step"]) == (True, None)


async def test_a_chat_that_ended_is_gone_at_the_next_look(growing, client):
    j, chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))
    assert len((await _ask(client))["chats"]) == 1
    j.write(j.line("turn_ended", turn="t1", reason="completed"))
    await to_end(source(j, chat.id))
    # The file is still there: a quiet chat has no step all the same.
    assert (await _ask(client))["chats"] == []


def _spy_on_documents(monkeypatch) -> list:
    asked: list = []
    real = state.document

    def spy(held, **kw):
        asked.append(held)
        return real(held, **kw)

    monkeypatch.setattr(glance.state, "document", spy)
    return asked


async def test_a_quiet_chat_is_filtered_by_the_database_not_read_every_time(growing, client, monkeypatch):
    """The list asks every couple of seconds: a chat whose state has no open
    turn and no helper cannot work or wait, so its document is not built."""
    j, chat = growing
    j.write(j.line("turn_ended", turn="t1", reason="completed"))
    await to_end(source(j, chat.id))
    asked = _spy_on_documents(monkeypatch)
    assert (await _ask(client))["chats"] == []
    assert asked == []


async def test_a_working_chat_is_still_read(growing, client, monkeypatch):
    j, _chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))
    asked = _spy_on_documents(monkeypatch)
    assert len((await _ask(client))["chats"]) == 1
    assert len(asked) == 1


async def test_the_open_file_is_found_by_name_without_listing_the_journals(growing, client, monkeypatch):
    """Asked every couple of seconds: the file of a known session is built
    from its id; the agent's journals are not listed for it."""
    from app.services import chat_journals

    j, _chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))

    def listed(_agent):
        raise AssertionError("the journals were listed")

    monkeypatch.setattr(chat_journals, "_journals_of", listed)
    got = await _only(client)
    assert got["step"] == {"kind": "read", "target": "b.txt"}


async def test_a_chat_nobody_has_heard_of_for_too_long_has_no_line(growing, client, monkeypatch):
    j, _chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))
    monkeypatch.setattr(state, "STALE_AFTER", __import__("datetime").timedelta(0))
    assert (await _ask(client))["chats"] == []


async def test_a_quiet_chat_is_not_listed(client, tmp_path):
    await _start(tmp_path)
    assert (await _ask(client))["chats"] == []


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_without_the_core_the_answer_is_an_empty_list(growing, client, monkeypatch, mode):
    monkeypatch.setattr(settings, "chat_core_mode", mode)
    assert await _ask(client) == {"chats": []}


async def test_the_record_off_is_an_empty_list_too(growing, client, monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", False)
    assert await _ask(client) == {"chats": []}


async def test_only_chats_the_person_may_see(growing, client):
    j, chat = growing
    owner, _ = await _user()
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.owner_user_id = owner.id
        s.add(row)
        await s.commit()
    _o, other = await _user("viewer")
    assert (await _ask(client, other))["chats"] == []
    _o, admin = await _user("admin")
    assert len((await _ask(client, admin))["chats"]) == 1


async def test_a_deleted_or_archived_chat_is_not_listed(growing, client):
    from datetime import datetime, timezone

    _j, chat = growing
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.archived_at = datetime.now(timezone.utc)
        s.add(row)
        await s.commit()
    assert (await _ask(client))["chats"] == []


async def test_it_needs_a_login(growing, client):
    assert (await client.get(URL)).status_code in (401, 403)


async def test_the_fixed_path_is_not_taken_for_a_chat(growing, client):
    """``/chats/live`` stands before the parameterised routes."""
    _u, auth = await _user()
    r = await client.get(URL, headers=auth)
    assert r.status_code == 200 and "chats" in r.json()


async def test_a_file_that_is_too_large_says_nothing_and_the_chat_still_works(growing, client, monkeypatch):
    j, _chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))
    monkeypatch.setattr(glance, "FILE_BYTES", 10)
    got = await _only(client)
    assert (got["working"], got["step"]) == (True, None)


async def test_one_chat_that_breaks_never_breaks_the_others(growing, host_home, client, monkeypatch):  # noqa: F811
    j, chat = growing
    folder = j.path.parent
    j2, chat2 = await _start(folder, legacy_agent_id=(await _row(chat.id)).legacy_agent_id, agent_default=False)
    j2.write(j2.line("turn_started", turn="t1", trigger="message", message="m1"))
    await to_end(source(j2, chat2.id))
    _open_state(j, tools=_tool("read", input={"path": "/a/one.txt"}))
    _open_state(j2, tools=_tool("edit", locations=["/a/two.txt"]))
    real = live.read

    def flaky(file, *a, **k):
        if file.path.name.startswith(j.native):
            raise RuntimeError("boom")
        return real(file, *a, **k)

    monkeypatch.setattr(live, "read", flaky)
    by_chat = {c["chatId"]: c for c in (await _ask(client))["chats"]}
    assert by_chat[str(chat.id)]["step"] is None and by_chat[str(chat.id)]["working"] is True
    assert by_chat[str(chat2.id)]["step"] == {"kind": "edit", "target": "two.txt"}


async def test_the_main_chat_says_so(growing, client):
    _j, chat = growing
    async with _db() as s:
        row = await s.get(Chat, chat.id)
    got = await _only(client)
    assert got["main"] is bool(row.agent_default)
    assert uuid.UUID(got["agentId"]) == row.legacy_agent_id


async def test_the_answer_has_only_what_the_list_needs(growing, client):
    j, _chat = growing
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))
    got = await _only(client)
    assert set(got) == {"chatId", "agentId", "main", "working", "waiting", "step", "waitingSince"}
    assert set(got["step"]) == {"kind", "target"}
    assert "b.txt" in json.dumps(got) and "/a/" not in json.dumps(got)


async def test_a_waiting_chat_says_since_when_it_waits(growing, client):
    """The list says "Needs you · 3 min": the time the open question was
    asked, from the journal — a working chat has none."""
    from datetime import datetime

    j, _chat = growing
    j.write(j.line("request_opened", key="req:1", turn="t1", request="question", data={}))
    await to_end(source(j, _chat.id))
    got = await _only(client)
    assert got["waiting"] is True
    assert datetime.fromisoformat(got["waitingSince"].replace("Z", "+00:00"))


async def test_a_chat_being_summarised_says_so_until_the_summary_is_there(growing, client):
    j, chat = growing
    j.write(j.say("msg:m1", "/compact keep the plan", turn=None))
    await to_end(source(j, chat.id))
    assert (await _only(client))["step"] == {"kind": "compact", "target": None}
    _open_state(j, tools=_tool("read", input={"path": "/a/b.txt"}))
    assert (await _only(client))["step"]["kind"] == "compact"
    j.write(j.line("compaction", turn="t1", key="compaction:1", data={"text": "done"}))
    await to_end(source(j, chat.id))
    assert (await _only(client))["step"] == {"kind": "read", "target": "b.txt"}


async def test_a_message_that_only_mentions_the_command_is_work_as_ever(growing, client):
    j, chat = growing
    j.write(j.say("msg:m1", "please /compact later", turn=None))
    await to_end(source(j, chat.id))
    assert (await _only(client))["step"] is None


async def test_a_working_chat_waits_since_nothing(growing, client):
    _j, _chat = growing
    _open_state(_j, tools=_tool("read", input={"path": "/a/b.txt"}))
    got = await _only(client)
    assert got["working"] is True and got["waitingSince"] is None
