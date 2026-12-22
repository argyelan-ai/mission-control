"""Commands by chat (ADR-117 §8, docs/specs/chat-commands.md): who may, where
they go, and that a "no" is only said when nothing was done."""
from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat
from app.models.reference_file import ReferenceFile
from app.routers import chat_commands
from app.services import agent_chat_input, chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.services.chat_core import state
from app.utils import utcnow
from tests.test_chat_core_read import BASE, _act, _user
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]

QUESTION = "req:el-0123456789ab"


def _modes(*values: str) -> dict:
    return {"configOptions": [{"id": "mode", "currentValue": values[0],
                               "options": [{"value": v, "name": v} for v in values]}]}


class Wire:
    """Every call that reaches a chat daemon, with the chat it names."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.says: dict[str, object] = {}
        self.states: dict[str | None, dict | None] = {None: _modes("default", "plan")}

    def transport(self, _agent, chat_id=None):
        def op(name: str, usual: dict):
            async def call(*args):
                self.calls.append((name, chat_id, *args))
                said = self.says.get(name, usual)
                if isinstance(said, Exception):
                    raise said
                return said
            return call

        return SimpleNamespace(cancel=op("cancel", {"ok": True}), state=op("state", {"ok": True, "busy": False}),
                               answer=op("answer", {"ok": True, "status": "answered"}), config=op("config", {"ok": True}))


@pytest.fixture
def wire(monkeypatch) -> Wire:
    w = Wire()
    monkeypatch.setattr(database, "async_session_maker", _db)
    for module in (agent_chat_input, chat_commands):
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


ALL = [("/cancel", {}), (f"/requests/{QUESTION}/answer", {"action": "decline"}), ("/mode", {"mode": "plan"})]


# ── Who, and on what ─────────────────────────────────────────────────────


@pytest.mark.parametrize("path, body", ALL)
async def test_it_goes_to_the_chat_it_names(ask, wire, place, path, body):
    assert (await ask(place.own, path, body))[0] in (200, 202)
    assert (await ask(place.more, path, body))[0] in (200, 202)
    assert [c[1] for c in wire.calls if c[0] != "state"] == [None, str(place.more)]


@pytest.mark.parametrize("path, body", [*ALL, ("/attachments", None)])
async def test_nobody_else_and_nothing_that_is_put_away(ask, client, wire, place, path, body):
    kw = {"files": {"file": ("a.txt", b"x")}} if body is None else {}

    async def of(chat_id, **more):
        return await ask(chat_id, path, body, **kw, **more)

    for role in ("viewer", "operator"):
        _u, auth = await _user(role=role)
        assert (await of(place.own, auth=auth))[0] == 403
    assert (await client.post(f"{BASE}/{place.own}{path}", json=body)).status_code == 401
    assert await of(uuid.uuid4()) == _no(404, "chat_not_found")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = utcnow()
        await s.commit()
    assert await of(place.more) == _no(409, "chat_archived")
    async with _db() as s:
        (await s.get(Chat, place.more)).archived_at = None
        await s.commit()
    await _act(place.more, chat_record.delete_chat)
    assert await of(place.more) == _no(404, "chat_not_found")
    assert wire.calls == [], "a refusal means that nothing was done"


async def test_somebody_elses_chat_is_not_there_for_an_admin_who_may_not_see_it(ask, wire, place, monkeypatch):
    async def unseen(*_a, **_k):
        return None

    monkeypatch.setattr(chat_record, "get_chat", unseen)
    assert await ask(place.own, "/cancel", {}) == _no(404, "chat_not_found") and wire.calls == []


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
    for op in ("cancel", "answer", "config"):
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
        assert await ask(place.own, "/cancel", {}) == (202, {})
        assert [c[0] for c in wire.calls] == ["state", "cancel"]


async def test_stop_ends_a_helper_after_the_reply(ask, wire, place):
    await _knows(place.own, helpers={"H": {"step": None}})
    assert await ask(place.own, "/cancel", {}) == (202, {})
    assert [c[0] for c in wire.calls] == ["cancel"], "the daemon would call this chat idle"


async def test_stop_where_nothing_is_known_just_stops(ask, wire, place):
    assert await ask(place.own, "/cancel", {}) == (202, {})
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
    assert await ask(chat_id, "/cancel", {}) == (202, {}) and keys == [(["Escape"], {})]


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
    assert await said("req:perm:t-1:call_1", decline) == _no(409, "unsupported")
    for odd in ("req:el-XYZ", "el-0123456789ab", "msg:m-1", QUESTION + "0"):
        assert await said(odd, decline) == _no(409, "conflict")
    assert await said(QUESTION, {"action": "accept"}) == _no(422, "bad_answer")
    assert await said(QUESTION, {"action": "accept", "content": {"q": "x" * 40_000}}) == _no(422, "bad_answer")
    assert (await said(QUESTION, {"action": "perhaps"}))[0] == 422
    assert wire.calls == []
    wire.says["answer"] = {"ok": False, "error": "not_pending"}
    assert await said(QUESTION, decline) == _no(409, "conflict")
    wire.says["answer"] = {"ok": False, "error": "bad_content", "detail": "no"}
    assert await said(QUESTION, {"action": "accept", "content": {}}) == _no(422, "bad_answer")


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
    wire.says["config"] = {"ok": False, "error": "other"}
    assert await ask(place.own, "/mode", {"mode": "plan"}) == _no(409, "agent_refused")
    wire.states[None] = _modes("default")
    assert await ask(place.own, "/mode", {"mode": "default"}) == _no(409, "unsupported")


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
    for exc, wanted in ((ReferenceTooLargeError("x"), (413, "too_large")), (ReferenceIngestError("x"), (415, "unsupported"))):
        async def refuse(*_a, _exc=exc, **_k):
            raise _exc

        monkeypatch.setattr(chat_commands, "store_reference", refuse)
        assert await ask(place.own, "/attachments", files={"file": ("a", b"x")}) == _no(*wanted)
    monkeypatch.setattr(agent_chat_input, "can_receive_input", lambda _a: False)
    assert await ask(place.own, "/attachments", files={"file": ("a", b"x")}) == _no(409, "unsupported")


# ── What a chat can do ───────────────────────────────────────────────────


async def test_the_state_says_what_the_chat_can_do(client, place):
    await _knows(place.own)
    _u, auth = await _user()

    async def can():
        return (await client.get(f"{BASE}/{place.own}/entries", headers=auth)).json()["state"]["capabilities"]

    assert await can() == {"cancel": "yes", "queue": "adapter", "attachments": ["file", "image"]}
    async with _db() as s:
        (await s.get(Chat, place.own)).harness = "unknown"
        await s.commit()
    assert await can() is None, "not declared is not known"


async def test_no_route_here_takes_an_agent():
    """ADR-117 §8: the lookup sits in one function."""
    app = Path(chat_commands.__file__).parents[1]
    names = {a.arg for n in ast.walk(ast.parse(Path(chat_commands.__file__).read_text()))
             if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) for a in n.args.args}
    assert not {n for n in names if "agent" in n}
    assert "legacy_agent_id" not in Path(chat_commands.__file__).read_text()
    assert (app / "services" / "chat_place.py").read_text().count("legacy_agent_id") == 2
