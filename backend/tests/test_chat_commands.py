"""Commands by chat (ADR-117 §8, docs/specs/chat-commands.md): who may, where
they go, and that a "no" is only said when nothing was done."""
from __future__ import annotations

import ast
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from sqlmodel import select

from app import database
from app.config import settings
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatSession
from app.models.reference_file import ReferenceFile
from app.routers import chat_commands
from app.services import agent_chat_input, chat_messages, chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.services.chat_core import state
from app.services import chat_place
from app.services.chat_place import REFUSALS
from app.services.reference_ingest import MAX_BYTES
from app.utils import utcnow
from tests.test_chat_core_read import BASE, _act, _user
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]

QUESTION = "req:el-0123456789ab"


def _modes(*values: str) -> dict:
    return {"configOptions": [{"id": "mode", "currentValue": values[0],
                               "options": [{"value": v, "name": v} for v in values]}]}


def _thinking(current: str, *levels: str) -> dict:
    """The thinking-level row of a program's own settings, beside the modes."""
    return {"configOptions": [{"id": "thinking", "category": "thought_level", "currentValue": current,
                               "options": [{"value": v, "name": v} for v in levels]}]}


class Wire:
    """Every call that reaches a chat daemon, with the chat it names."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.says: dict[str, object] = {}
        self.states: dict[str | None, dict | None] = {None: _modes("default", "plan")}

    def transport(self, _agent, chat_id=None):
        def op(name: str, usual: dict):
            async def call(*args, **_kw):
                self.calls.append((name, chat_id, *args))
                said = self.says.get(name, usual)
                if isinstance(said, Exception):
                    raise said
                return said
            return call

        return SimpleNamespace(cancel=op("cancel", {"ok": True}), state=op("state", {"ok": True, "busy": False}),
                               open_now=op("open", {"ok": True}), answer=op("answer", {"ok": True, "status": "answered"}), config=op("config", {"ok": True}))


@pytest.fixture
def wire(monkeypatch) -> Wire:
    w = Wire()
    monkeypatch.setattr(database, "async_session_maker", _db)
    for module in (agent_chat_input, chat_commands, chat_messages):
        monkeypatch.setattr(module, "transport_for", w.transport)
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: w.states[None])
    monkeypatch.setattr(agent_chat_input, "read_further_chat_state", lambda _a, c: w.states.get(c))
    return w


@pytest.fixture
async def place(make_agent):
    """An agent with its own chat and a further one."""
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    async with _db() as s:
        own = Chat(title="own", harness="omp", legacy_agent_id=agent.id, agent_default=True)
        more = Chat(title="more", harness="omp", legacy_agent_id=agent.id, native_session_id="s-1")
        s.add_all([own, more])
        await s.commit()
        return SimpleNamespace(agent=agent, own=own.id, more=more.id)


@pytest.fixture
async def ask(client):
    _u, auth = await _user(role="admin")

    async def _ask(chat_id, path: str, body=None, **kw):
        kw = {"json": body} | kw if "files" not in kw else kw
        got = await client.post(f"{BASE}/{chat_id}{path}", headers=kw.pop("auth", auth), **kw)
        return got.status_code, got.json()

    return _ask


def _no(status: int, reason: str) -> tuple:
    return status, {"detail": {"reason": reason}}


@pytest.fixture
def omp_home(tmp_path, monkeypatch):
    from app.services import omp_chat, transcript_chat
    from app.services import workspace_diff as wd

    home = tmp_path / "home"
    monkeypatch.setattr(omp_chat, "_host_home", lambda: home)
    monkeypatch.setattr(wd, "_host_home", lambda: home)
    monkeypatch.setattr(transcript_chat, "_host_home", lambda: home)
    return home


async def _give_folder(chat_id, root: Path, cwd: str, native: str) -> None:
    async with _db() as s:
        chat = await s.get(Chat, chat_id)
        chat.workspace_path = str(root)
        s.add(ChatSession(chat_id=chat_id, native_session_id=native, cwd=cwd))
        await s.commit()


async def _seen(client, chat_id, auth, **params):
    got = await client.get(f"{BASE}/{chat_id}/files", headers=auth, params=params)
    return got.status_code, got.json()


async def _commands(client, chat_id, auth):
    got = await client.get(f"{BASE}/{chat_id}/commands", headers=auth)
    return got.status_code, got.json()


ALL = [("/open", None), ("/cancel", {}), (f"/requests/{QUESTION}/answer", {"action": "decline"}), ("/mode", {"mode": "plan"})]


# ── Who, and on what ─────────────────────────────────────────────────────


@pytest.mark.parametrize("path, body", ALL)
async def test_it_goes_to_the_chat_it_names(ask, wire, place, path, body):
    assert (await ask(place.own, path, body))[0] in (200, 202)
    assert (await ask(place.more, path, body))[0] in (200, 202)
    assert [c[1] for c in wire.calls if c[0] != "state"] == [None, str(place.more)]


@pytest.mark.parametrize("path, body", [*ALL, ("/effort", {"level": "high"}), ("/attachments", None)])
async def test_nobody_else_and_nothing_that_is_put_away(ask, client, wire, place, path, body):
    kw = {"files": {"file": ("a.txt", b"x")}} if body is None else {}

    async def of(chat_id, **more):
        return await ask(chat_id, path, body, **kw, **more)

    for role in ("viewer", "operator"):
        _u, auth = await _user(role=role)
        assert (await of(place.own, auth=auth))[0] == 403
    assert (await client.post(f"{BASE}/{place.own}{path}", json=body)).status_code == 401
    assert await of(uuid.uuid4()) == _no(404, "chat_gone")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = utcnow()
        await s.commit()
    assert await of(place.more) == _no(409, "chat_archived")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = None
        await s.commit()
    await _act(place.more, chat_record.delete_chat)
    assert await of(place.more) == _no(404, "chat_gone")
    assert wire.calls == [], "a refusal means that nothing was done"


async def test_somebody_elses_chat_is_not_there_for_an_admin_who_may_not_see_it(ask, wire, place, monkeypatch):
    async def unseen(*_a, **_k):
        return None

    monkeypatch.setattr(chat_record, "get_chat", unseen)
    assert await ask(place.own, "/cancel", {}) == _no(404, "chat_gone") and wire.calls == []


async def test_without_the_record_there_is_nothing(ask, wire, place, monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", False)
    assert await ask(place.own, "/cancel", {}) == _no(404, "chat_record_disabled")


async def test_a_chat_without_a_place_or_on_another_harness(ask, wire, place):
    async with _db() as s:
        lone, other = Chat(title="x"), Chat(title="y", harness="kimi", legacy_agent_id=place.agent.id)
        s.add_all([lone, other])
        await s.commit()
        ids = lone.id, other.id
    for chat_id in ids:
        assert await ask(chat_id, "/cancel", {}) == _no(409, "unsupported")


@pytest.mark.parametrize("path, body", ALL)
async def test_no_answer_from_the_agent_is_never_a_no(ask, wire, place, path, body):
    for op in ("open", "cancel", "answer", "config"):
        wire.says[op] = AcpChatUnreachableError("gone")
    assert await ask(place.own, path, body) == _no(503, "agent_unreachable")


# ── Stop ─────────────────────────────────────────────────────────────────


async def _knows(chat_id, **facts):
    async with _db() as s:
        row = await s.get(Chat, chat_id)
        row.state = state.merge([("s", state.empty() | {"heard": state.now_utc().isoformat()} | facts)])
        await s.commit()


async def test_stop_says_nothing_running_only_when_both_are_sure(ask, wire, place):
    await _knows(place.own)
    assert await ask(place.own, "/cancel", {}) == _no(409, "nothing_running")
    assert [c[0] for c in wire.calls] == ["state"]
    # A message of a moment ago: the document does not know its turn yet.
    for busy in ({"busy": True}, {"busy": False, "queue": [{}]}, {"busy": False, "opening": True}):
        wire.calls.clear()
        wire.says["state"] = {"ok": True, **busy}
        assert await ask(place.own, "/cancel", {}) == (202, {"withdrawn": [], "kept": []})
        assert [c[0] for c in wire.calls] == ["state", "cancel"]


async def test_stop_comes_first_whatever_else_was_asked(ask, wire, place):
    """With an agent that cannot take back, too."""
    assert await ask(place.own, "/cancel", {"takeBack": True}) == (202, {"withdrawn": [], "kept": []})
    assert await ask(place.own, "/cancel") == (202, {"withdrawn": [], "kept": []}), "no body is fine too"
    assert [c[0] for c in wire.calls] == ["cancel", "cancel"]


async def test_stop_ends_a_helper_after_the_reply(ask, wire, place):
    await _knows(place.own, helpers={"H": {"step": None}})
    assert await ask(place.own, "/cancel", {}) == (202, {"withdrawn": [], "kept": []})
    assert [c[0] for c in wire.calls] == ["cancel"], "the daemon would call this chat idle"


async def test_stop_where_nothing_is_known_just_stops(ask, wire, place):
    assert await ask(place.own, "/cancel", {}) == (202, {"withdrawn": [], "kept": []})
    assert [c[0] for c in wire.calls] == ["cancel"]


async def test_stop_in_a_terminal_chat_is_the_key_it_always_was(ask, wire, make_agent, monkeypatch):
    agent = await make_agent(name="C", slug="c", harness="claude")
    async with _db() as s:
        chat = Chat(title="c", harness="claude", legacy_agent_id=agent.id, agent_default=True)
        s.add(chat)
        await s.commit()
        chat_id = chat.id
    keys = []

    async def send_keys(_agent, pressed, **kw):
        keys.append((pressed, kw))

    monkeypatch.setattr(agent_chat_input, "send_keys", send_keys)
    assert await ask(chat_id, "/cancel", {}) == (202, {"withdrawn": [], "kept": []}) and keys == [(["Escape"], {})]
    assert await ask(chat_id, "/cancel", {"turn": "t-1"}) == _no(409, "unsupported"), "nobody can say which turn runs"
    assert len(keys) == 1, "and so no key is pressed"


# ── Answers ──────────────────────────────────────────────────────────────


async def test_an_answer_goes_by_the_key_of_the_entry(ask, wire, place):
    path = f"/requests/{QUESTION}/answer"
    assert await ask(place.own, path, {"action": "accept", "content": {"q": "Red"}}) == (200, {})
    assert await ask(place.own, path, {"action": "cancel", "content": {"q": "Red"}}) == (200, {})
    assert wire.calls == [("answer", None, "el-0123456789ab", "accept", {"q": "Red"}),
                          ("answer", None, "el-0123456789ab", "cancel", None)]


async def test_what_cannot_be_answered(ask, wire, place):
    async def said(key, body):
        return await ask(place.own, f"/requests/{key}/answer", body)

    decline = {"action": "decline"}
    assert await said("req:perm:t-1:call_1", {"action": "accept", "content": {"choice": "allow_once"}}) == \
        _no(409, "question_changed"), "nobody has said what he saw"
    for odd in ("req:el-XYZ", "el-0123456789ab", "msg:m-1", QUESTION + "0"):
        assert await said(odd, decline) == _no(409, "conflict")
    assert await said(QUESTION, {"action": "accept"}) == _no(422, "bad_answer")
    assert await said(QUESTION, {"action": "accept", "content": {"q": "x" * 40_000}}) == _no(422, "bad_answer")
    assert await said(QUESTION, {"action": "perhaps"}) == _no(422, "bad_request")
    assert wire.calls == []
    wire.says["answer"] = {"ok": False, "error": "not_pending"}
    assert await said(QUESTION, decline) == _no(409, "conflict")
    wire.says["answer"] = {"ok": False, "error": "bad_content", "detail": "no"}
    assert await said(QUESTION, {"action": "accept", "content": {}}) == _no(422, "bad_answer")


@pytest.mark.parametrize("key", ["req:perm:t-1:call/1", "req:perm:a b?c#d%2F", "req:perm:schl\u00fcssel \U0001f511", "req:perm:../../x"])
async def test_a_key_can_hold_anything(ask, wire, place, key):
    said = await ask(place.own, f"/requests/{quote(key, safe='')}/answer", {"action": "decline"})
    assert said == _no(409, "conflict") and wire.calls == [], "the whole key arrived, and none that is open is called so"


# ── Mode ─────────────────────────────────────────────────────────────────


async def test_the_mode_is_checked_against_the_offer_of_this_chat(ask, wire, place):
    wire.states[str(place.more)] = _modes("default", "review")
    assert await ask(place.more, "/mode", {"mode": "review"}) == (200, {})
    assert await ask(place.more, "/mode", {"mode": "plan"}) == _no(409, "unsupported")
    assert await ask(place.own, "/mode", {"mode": "plan"}) == (200, {})
    assert [c[1:] for c in wire.calls] == [(str(place.more), "mode", "review"), (None, "mode", "plan")]


async def test_not_while_something_runs_and_not_where_there_is_no_choice(ask, wire, place):
    for error in ("busy", "question_open"):
        wire.says["config"] = {"ok": False, "error": error}
        assert await ask(place.own, "/mode", {"mode": "plan"}) == _no(409, "agent_busy")
    for error in ("not_started", "chat_opening"):
        wire.says["config"] = {"ok": False, "error": error}
        assert await ask(place.own, "/mode", {"mode": "plan"}) == _no(503, "agent_unreachable"), "nobody knows"
    wire.says["config"] = {"ok": False, "error": "other"}
    assert await ask(place.own, "/mode", {"mode": "plan"}) == _no(409, "agent_refused")
    wire.states[None] = _modes("default")
    assert await ask(place.own, "/mode", {"mode": "plan"}) == _no(409, "unsupported")
    wire.says["config"] = {"ok": True}
    assert await ask(place.own, "/mode", {"mode": "default"}) == (200, {}), "out of plan mode there is always a way"


# ── Effort ───────────────────────────────────────────────────────────────


async def test_the_effort_is_checked_against_the_offer_of_this_chat(ask, wire, place):
    wire.states[str(place.more)] = _thinking("low", "low", "high")
    wire.states[None] = _thinking("medium", "off", "medium", "high")
    assert await ask(place.more, "/effort", {"level": "high"}) == (200, {})
    assert await ask(place.more, "/effort", {"level": "medium"}) == _no(409, "unsupported"), "another chat, another ladder"
    assert await ask(place.own, "/effort", {"level": "medium"}) == (200, {})
    assert [c[1:] for c in wire.calls] == [(str(place.more), "thinking", "high"), (None, "thinking", "medium")]


async def test_a_chat_that_offers_no_levels_takes_none(ask, wire, place):
    wire.states[None] = _modes("default", "plan")
    assert await ask(place.own, "/effort", {"level": "high"}) == _no(409, "unsupported")
    wire.states[None] = None
    assert await ask(place.own, "/effort", {"level": "high"}) == _no(409, "unsupported")
    assert wire.calls == [], "nothing was asked of the program"


async def test_a_level_is_taken_while_an_answer_runs_and_a_refusal_is_said(ask, wire, place):
    wire.states[None] = _thinking("medium", "low", "medium", "high")
    wire.says["state"] = {"ok": True, "busy": True}
    assert await ask(place.own, "/effort", {"level": "low"}) == (200, {}), "it counts for the next answer"
    wire.says["config"] = {"ok": False, "error": "rpc_error", "detail": "x"}
    assert await ask(place.own, "/effort", {"level": "high"}) == _no(409, "agent_refused")
    wire.says["config"] = AcpChatUnreachableError("gone")
    assert await ask(place.own, "/effort", {"level": "high"}) == _no(503, "agent_unreachable")


async def test_a_level_is_never_typed_into_a_terminal(ask, wire, place, monkeypatch):
    from app.services import agent_chat_input

    typed = []

    async def type_it(*a, **k):
        typed.append(a)

    wire.states[None] = _thinking("medium", "low", "medium", "high")
    monkeypatch.setattr(agent_chat_input, "headless_chat_kind", lambda agent: None)
    monkeypatch.setattr(agent_chat_input, "set_effort", type_it)
    assert await ask(place.own, "/effort", {"level": "high"}) == _no(409, "unsupported")
    assert typed == [] and wire.calls == []


async def test_a_paused_chat_takes_no_level(ask, wire, place, monkeypatch):
    wire.states[None] = _thinking("medium", "low", "medium")
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    async with _db() as s:
        (await s.get(Chat, place.own)).core_since = utcnow()
        await s.commit()
    assert await ask(place.own, "/effort", {"level": "low"}) == _no(409, "chat_paused")
    assert wire.calls == []


# ── Files ────────────────────────────────────────────────────────────────


async def test_a_file_lies_where_the_agent_reads_it_and_no_path_goes_out(ask, wire, place, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    status, said = await ask(place.more, "/attachments", files={"file": ("a b.png", b"png", "image/png")})
    assert status == 201 and set(said) == {"id", "name", "size", "mime"}
    assert (said["name"], said["size"], said["mime"]) == ("a b.png", 3, "image/png")
    async with _db() as s:
        ref = (await s.exec(select(ReferenceFile))).one()
    assert (str(ref.id), ref.agent_id) == (said["id"], place.agent.id)
    assert (tmp_path / ".mc" / "references" / ref.rel_path).read_bytes() == b"png"


async def test_files_that_are_refused(ask, wire, place, tmp_path, monkeypatch):
    from app.services.reference_ingest import ReferenceIngestError, ReferenceTooLargeError

    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    assert await ask(place.own, "/attachments", files={"file": ("a", b"")}) == _no(422, "empty_file")
    for exc, wanted in ((ReferenceTooLargeError("x"), (413, "too_large")), (ReferenceIngestError("x"), (415, "unsupported_file"))):
        async def refuse(*_a, _exc=exc, **_k):
            raise _exc

        monkeypatch.setattr(chat_commands, "store_reference", refuse)
        assert await ask(place.own, "/attachments", files={"file": ("a", b"x")}) == _no(*wanted)
    monkeypatch.setattr(agent_chat_input, "can_receive_input", lambda _a: False)
    assert await ask(place.own, "/attachments", files={"file": ("a", b"x")}) == _no(409, "unsupported")


async def test_files_are_those_of_this_chat_only(ask, client, place, omp_home):
    own_root = omp_home / ".mc" / "workspaces" / "own"
    other_root = omp_home / ".mc" / "workspaces" / "other"
    for root, *names in ((own_root, "proj/README.md", "proj/src/Composer.tsx"),
                         (other_root, "elsewhere/secret.txt")):
        for name in names:
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
    await _give_folder(place.own, own_root, "/workspace/proj", "own-1")
    await _give_folder(place.more, other_root, "/workspace/elsewhere", "more-1")
    _u, auth = await _user(role="admin")

    status, said = await _seen(client, place.own, auth, q="comp")

    assert status == 200, said
    assert said == {"root": "/workspace/proj",
                    "files": [{"path": "src/Composer.tsx", "name": "Composer.tsx"}],
                    "truncated": False}
    status, said = await _seen(client, place.more, auth)
    assert status == 200
    assert said["root"] == "/workspace/elsewhere"
    assert [f["name"] for f in said["files"]] == ["secret.txt"]


async def test_files_are_never_picked_from_another_sessions_folder(client, place, omp_home):
    own_root = omp_home / ".mc" / "workspaces" / "own"
    other_root = omp_home / ".mc" / "workspaces" / "other"
    for root, name in ((own_root, "proj/own.txt"), (other_root, "elsewhere/other.txt")):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    await _give_folder(place.own, own_root, "/workspace/proj", "own-1")
    await _give_folder(place.more, other_root, "/workspace/elsewhere", "more-1")
    _u, auth = await _user(role="admin")

    status, said = await _seen(client, place.own, auth)

    assert status == 200, said
    assert said["root"] == "/workspace/proj"
    assert [f["path"] for f in said["files"]] == ["own.txt"]


async def test_files_leave_out_symlinks_going_outside(client, place, omp_home, tmp_path):
    root = omp_home / ".mc" / "workspaces" / "own"
    project = root / "proj"
    project.mkdir(parents=True)
    (project / "keep.txt").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x")
    os.symlink(outside, project / "escape")
    os.symlink(outside / "secret.txt", project / "link.txt")
    await _give_folder(place.own, root, "/workspace/proj", "own-1")
    _u, auth = await _user(role="admin")

    status, said = await _seen(client, place.own, auth)

    assert status == 200, said
    assert [f["path"] for f in said["files"]] == ["keep.txt"]


async def test_a_chat_that_has_not_started_shows_the_folder_it_will_begin_in(client, place, omp_home):
    root = omp_home / ".mc" / "workspaces" / "own"
    root.mkdir(parents=True)
    (root / "begin.txt").write_text("x")
    async with _db() as s:
        agent = await s.get(Agent, (await s.get(Chat, place.own)).legacy_agent_id)
        agent.workspace_path = str(root)
        await s.commit()
    _u, auth = await _user(role="admin")

    status, said = await _seen(client, place.own, auth)

    assert status == 200, said
    assert [f["path"] for f in said["files"]] == ["begin.txt"]


async def test_files_without_a_folder_are_no_workspace(client, place, omp_home):
    _u, auth = await _user(role="admin")
    assert await _seen(client, place.own, auth) == _no(404, "no_workspace")


async def test_files_are_not_there_for_a_stranger_or_a_chat_put_away(client, place, omp_home):
    for role in ("viewer", "operator"):
        _u, auth = await _user(role=role)
        assert (await _seen(client, place.own, auth))[0] == 403
    _u, auth = await _user(role="admin")
    assert (await client.get(f"{BASE}/{place.own}/files")).status_code == 401
    assert await _seen(client, uuid.uuid4(), auth) == _no(404, "chat_gone")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = utcnow()
        await s.commit()
    assert await _seen(client, place.more, auth) == _no(409, "chat_archived")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = None
        await s.commit()
    await _act(place.more, chat_record.delete_chat)
    assert await _seen(client, place.more, auth) == _no(404, "chat_gone")


# ── Slash commands ───────────────────────────────────────────────────────


async def test_commands_are_the_ones_of_the_program_without_what_mc_handles_itself(client, place, monkeypatch):
    asked = []

    async def reported(agent):
        asked.append(agent.id)
        return {"slashCommands": [
            {"name": "model", "description": "Set the model"},
            {"name": "new", "description": "own"},
            {"name": "CLEAR", "description": "own"},
            {"name": "Context", "description": "own"},
            {"name": "a" * 65, "description": "too long"},
            {"name": "  plan-review ", "description": " " + "d" * 250},
            {"name": "", "description": "empty"},
            {"name": "/model", "description": "again"},
            {"name": "bad name", "description": "x"},
            {"name": 7, "description": "x"},
            "not a row",
            {"name": "help", "description": None},
            {"name": "help", "description": "again"},
        ]}

    monkeypatch.setattr(agent_chat_input, "slash_command_capabilities", reported)
    _u, auth = await _user(role="admin")

    assert await _commands(client, place.own, auth) == (200, {"commands": [
        {"name": "model", "description": "Set the model"},
        {"name": "plan-review", "description": "d" * 200},
        {"name": "help", "description": None},
    ]})
    assert asked == [place.agent.id]


async def test_commands_stop_after_three_hundred(client, place, monkeypatch):
    async def many(_agent):
        return {"slashCommands": [{"name": f"c{i}", "description": f"n{i}"} for i in range(350)]}

    monkeypatch.setattr(agent_chat_input, "slash_command_capabilities", many)
    _u, auth = await _user(role="admin")

    status, said = await _commands(client, place.own, auth)
    assert status == 200
    assert [c["name"] for c in said["commands"]] == [f"c{i}" for i in range(300)]


async def test_commands_come_from_the_program_of_this_chat_and_send_nothing(client, wire, place):
    wire.states[None] = _modes("default", "plan") | {"commands": [
        {"name": "build", "description": "Build it"},
        {"name": "new", "description": "Start over"},
        {"name": "clear", "description": "Wipe it"},
    ]}
    _u, auth = await _user(role="admin")

    assert await _commands(client, place.own, auth) == (200, {"commands": [{"name": "build", "description": "Build it"}]})
    assert wire.calls == []


async def test_commands_are_not_there_for_a_stranger_or_a_chat_put_away(client, wire, place):
    for role in ("viewer", "operator"):
        _u, auth = await _user(role=role)
        assert (await _commands(client, place.own, auth))[0] == 403
    _u, auth = await _user(role="admin")
    assert (await client.get(f"{BASE}/{place.own}/commands")).status_code == 401
    assert await _commands(client, uuid.uuid4(), auth) == _no(404, "chat_gone")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = utcnow()
        await s.commit()
    assert await _commands(client, place.more, auth) == _no(409, "chat_archived")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = None
        await s.commit()
    await _act(place.more, chat_record.delete_chat)
    assert await _commands(client, place.more, auth) == _no(404, "chat_gone")


# ── What a chat can do ───────────────────────────────────────────────────


async def test_the_state_says_what_the_chat_can_do(client, place, monkeypatch):
    monkeypatch.setattr("app.services.acp_chat_transport.read_acp_chat_state", lambda _a: {"messageIds": True, **says})
    says = {}
    await _knows(place.own)
    _u, auth = await _user()

    async def can():
        return (await client.get(f"{BASE}/{place.own}/entries", headers=auth)).json()["state"]["capabilities"]

    assert await can() == {"cancel": "yes", "queue": "adapter", "messageIds": True, "open": False, "attachments": ["file", "image"],
                           "attachmentLimits": {"bytes": MAX_BYTES, "count": 20}}
    says["opensNow"] = True
    chat_place._said.clear()
    assert (await can())["open"] is True, "this image knows it"
    async with _db() as s:
        (await s.get(Chat, place.own)).harness = "unknown"
        await s.commit()
    assert await can() is None, "not declared is not known"


@pytest.mark.parametrize("path, body", [
    ("/cancel", {"takeBack": "perhaps"}), ("/cancel", {"others": []}), ("/cancel", {"takeBack": True, "others": []}),
    ("/cancel", {"takeBack": [], "others": "x"}), ("/cancel", [1]), ("/mode", {}), ("/mode", {"mode": 1}),
    ("/mode", {"mode": "x" * 65}), ("/effort", {}), ("/effort", {"level": 1}), ("/effort", {"level": "x" * 65}), (f"/requests/{QUESTION}/answer", {}), ("/attachments", {"file": 1})])
async def test_a_request_of_the_wrong_shape_has_a_code_too(ask, wire, place, path, body):
    assert await ask(place.own, path, body) == _no(422, "bad_request") and wire.calls == []


@pytest.mark.parametrize("said, answer", [
    ({"ok": True}, (202, {})), ({"ok": False, "error": "nothing_to_open"}, _no(409, "nothing_to_open")),
    ({"ok": False, "error": "unknown_op"}, _no(409, "unsupported")), ({"ok": False, "error": "odd"}, _no(409, "agent_refused"))], ids=str)
async def test_the_next_try_comes_now(ask, wire, place, said, answer):
    wire.says["open"] = said
    assert await ask(place.own, "/open") == answer
    assert [c[:2] for c in wire.calls] == [("open", None)]


async def test_that_is_no_chat_id_at_all(ask):
    assert await ask("nonsense", "/cancel", {}) == _no(422, "bad_request")


async def test_a_reader_is_told_the_same_word_when_the_chat_is_gone(client):
    _u, auth = await _user()
    for path in ("entries", "events"):
        got = await client.get(f"{BASE}/{uuid.uuid4()}/{path}", headers=auth)
        assert (got.status_code, got.json()) == _no(404, "chat_gone")


# ── The table of the spec ────────────────────────────────────────────────

APP = Path(chat_commands.__file__).parents[1]
SPEC = (APP.parents[1] / "docs" / "specs" / "chat-commands.md").read_text()
#: Said in front of the routes, by status.
IN_FRONT = {"signed_out", "not_allowed", "too_many"}


async def test_the_codes_are_the_ones_of_the_spec_in_both_directions():
    table = SPEC[SPEC.index("## Every refusal"):]
    said = {code: int(status) for status, code in re.findall(r"^\| (\d{3}) \| `([a-z_]+)` \|", table, re.M)}
    assert {k: v for k, v in said.items() if k not in IN_FRONT} == REFUSALS and IN_FRONT <= said.keys()
    # Every code the text above the table names is in it.
    named = {c for line in SPEC.splitlines() if re.match(r"\s*- \*\*4|.*\*\*4\d\d\*\* `", line)
             for c in re.findall(r"`([a-z]+(?:_[a-z]+)+)`", line)} - {"empty_turn"}
    assert named <= said.keys(), named - said.keys()


async def test_every_code_is_used_and_none_is_made_up():
    used = set()
    for name in ("routers/chat_commands.py", "routers/chat_computer.py", "services/chat_place.py",
                 "services/chat_messages.py", "services/chat_stops.py"):
        text = (APP / name).read_text()
        used |= set(re.findall(r'(?:Refused|_no)\("([a-z_]+)"[,)]', text))
        assert not re.search(r'HTTPException\(\d', text), "a status without a code of the table"
    assert used == REFUSALS.keys()


async def test_no_route_here_takes_an_agent():
    """ADR-117 §8: the lookup sits in one function."""
    app = Path(chat_commands.__file__).parents[1]
    names = {a.arg for n in ast.walk(ast.parse(Path(chat_commands.__file__).read_text()))
             if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) for a in n.args.args}
    assert names and not {n for n in names if "agent" in n}
    assert "legacy_agent_id" not in Path(chat_commands.__file__).read_text()
    # Two in the lookup, one where a chat's own place keeps the agent's id
    # for what is filed by agent (ADR-121, ``program_for``).
    assert (app / "services" / "chat_place.py").read_text().count("legacy_agent_id") == 3


async def test_too_many_chats_at_work_says_which(ask, wire, place):  # noqa: F811
    """A place names ids; another agent's chats are not told by it."""
    async with _db() as s:
        strange = Chat(title="somebody else's", harness="omp")
        s.add(strange)
        await s.commit()
        strange_id = strange.id
    full = {"ok": False, "error": "chats_busy", "limit": 3, "chats": [str(place.more), str(strange_id), "x", None]}
    wire.says |= {"config": full}
    said = (409, {"detail": {"reason": "chats_busy", "limit": 3, "chats": [{"chatId": str(place.more), "title": "more"}]}})
    assert await ask(place.own, "/mode", {"mode": "plan"}) == said
    wire.says |= {"config": {"ok": False, "error": "chats_busy"}}
    assert (await ask(place.own, "/mode", {"mode": "plan"}))[1]["detail"] == {"reason": "chats_busy", "limit": None, "chats": []}, \
        "an older image"
