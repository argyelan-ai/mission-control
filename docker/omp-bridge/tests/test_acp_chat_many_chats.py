#!/usr/bin/env python3
"""Chats slice S2 — many chats on one agent's chat daemon (acp_chat_pool).

Contract (acp_chat_pool docstring):

* no `chatId` = the default session, byte-for-byte the old op table — and
  MC is never asked (the backend sends `chatId` only with its record flag on);
* `chatId` = that chat's own session: `session/new` + pin in MC the first
  time, `session/load` of the pinned id after a restart, own pointer and
  state mirror under `.mc/chats/<id>/`, transcript copy in `.mc/` named by
  its own session id (the record's importer routes it by that id);
* MC is the truth about the native session; a chat MC does not know is
  refused; MC down = the chat's own pointer, never a new chat;
* `/new` on a further chat is refused (`chat_pinned`); the agent's default
  chat (`follow_agent`) is the default session;
* at most `max_open` further chats hold a child; the least recently used
  idle one gives way and loads again on its next message.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402
import acp_chat_pool  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import FakeClient, SESSION_RESULT, read_lines, user_texts  # noqa: E402

A = "aaaaaaaa-0000-4000-8000-000000000001"
B = "bbbbbbbb-0000-4000-8000-000000000002"
C = "cccccccc-0000-4000-8000-000000000003"
DEFAULT_CHAT = "dddddddd-0000-4000-8000-000000000004"


class FakeMc:
    """MC's two agent-token routes, with resume_plan's rules (S2a #1041)."""

    def __init__(self, known=(A, B, C), default_chat=DEFAULT_CHAT, down=False):
        self.known = set(known)
        self.default_chat = default_chat
        self.pins: dict[str, str] = {}
        self.calls: list[tuple] = []
        self.down = down
        self.conflict = False

    def resume(self, chat_id):
        self.calls.append(("resume", chat_id))
        if self.down:
            raise acp_chat_pool.McUnreachable("down")
        if chat_id == self.default_chat:
            return {"chatId": chat_id, "agentDefault": True, "action": "follow_agent"}
        if chat_id not in self.known:
            raise acp_chat_pool.ChatUnknown(chat_id)
        native = self.pins.get(chat_id)
        plan = {"chatId": chat_id, "harness": "omp", "style": "acp", "agentDefault": False,
                "nativeSessionId": native, "action": "resume" if native else "start"}
        plan["acp"] = {"method": "session/load", "sessionId": native} if native else {"method": "session/new"}
        return plan

    def pin(self, chat_id, native):
        self.calls.append(("pin", chat_id, native))
        if self.down:
            raise acp_chat_pool.McUnreachable("down")
        if self.conflict:
            raise acp_chat_pool.PinConflict("pinned_by_other_chat")
        # The real route (chat_record.pin_native_session): idempotent for
        # the same id, a second id is refused, another chat's id too.
        held = self.pins.get(chat_id)
        if held is not None and held != native:
            raise acp_chat_pool.PinConflict("already_pinned")
        if any(n == native and c != chat_id for c, n in self.pins.items()):
            raise acp_chat_pool.PinConflict("pinned_by_other_chat")
        self.pins[chat_id] = native
        return {"id": chat_id, "nativeSessionId": native}


class Harness:
    """A sessions tree, a default session and a pool, all on fakes."""

    def __init__(self, tmp: Path, mc: FakeMc, *, ids=None, max_open=3, turns=None,
                 client_class=None):
        self.tmp = tmp
        self.mc = mc
        self.sessions_dir = tmp / "omp-sessions" / "--workspace--"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.default_client = FakeClient(session_result=dict(SESSION_RESULT, sessionId="sid-default"),
                                         turns=turns)
        self.default = acp_chat.ChatSession(
            client_factory=lambda: self.default_client,
            cwd=str(tmp / "work"), state_dir=self.sessions_dir, sessions_dir=self.sessions_dir,
        )
        self.default.start()
        self.clients: list[FakeClient] = []
        self._ids = list(ids or [])

        #: Set by a test: every further child fails `session/load` with it.
        self.load_raises = None
        make = client_class or FakeClient

        def client_factory():
            client = make(session_result=dict(SESSION_RESULT),
                          new_ids=[self._ids.pop(0)] if self._ids else None,
                          load_raises=self.load_raises)
            self.clients.append(client)
            return client

        self.pool = acp_chat_pool.build_pool(self.default, mc=mc, client_factory=client_factory,
                                             max_open=max_open)

    def send(self, request):
        return acp_chat_pool.dispatch(self.pool, self.default, request)

    def chat(self, chat_id):
        """The chat's open session, once its opening thread is done."""
        return self.pool.wait_open(chat_id)

    def close(self):
        self.pool.close()
        self.default.close()


def _wait(session):
    assert session.wait_idle(5)


# ── without chatId: exactly today's behaviour ─────────────────────────────


def test_no_chat_id_is_the_default_session_and_never_asks_mc(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc)
    try:
        answer = h.send({"op": "prompt", "text": "hello"})
        assert answer["ok"] is True and "chatId" not in answer
        _wait(h.default)
        assert ("prompt", "sid-default", "hello") in h.default_client.calls
        assert h.clients == [] and mc.calls == []
        state = h.send({"op": "state"})
        assert state["sessionId"] == "sid-default"
        # the same answer the old op table gives
        assert set(state) == set({"ok": True, **h.default.state()})
        assert h.send({"op": "new_session"})["ok"] is True
    finally:
        h.close()


def test_a_server_without_a_pool_refuses_chat_ids(tmp_path):
    h = Harness(tmp_path, FakeMc())
    try:
        answer = acp_chat_pool.dispatch(None, h.default, {"op": "prompt", "text": "x", "chatId": A})
        assert answer == {"ok": False, "error": "chats_unsupported"}
        assert h.default_client.calls.count(("prompt", "sid-default", "x")) == 0
    finally:
        h.close()


# ── a further chat: its own session, pinned in MC ─────────────────────────


def test_first_message_opens_its_own_session_and_pins_it(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a"])
    try:
        answer = h.send({"op": "prompt", "text": "for A", "chatId": A})
        assert answer["ok"] is True and answer["chatId"] == A
        chat = h.chat(A)
        _wait(chat)
        client = h.clients[0]
        assert ("new_session", str(tmp_path / "work")) in client.calls
        assert ("prompt", "sid-a", "for A") in client.calls
        assert mc.pins == {A: "sid-a"}
        # its own transcript copy, named by its own session id, in `.mc/`
        assert chat.transcript_path.parent == h.sessions_dir / ".mc"
        assert chat.transcript_path.name.endswith("_sid-a.jsonl")
        assert user_texts(read_lines(chat.transcript_path)) == ["for A"]
        # its own pointer + state mirror, deeper than the backend's pointer search
        own = h.sessions_dir / ".mc" / "chats" / A
        assert json.loads((own / "acp-chat.json").read_text())["sessionId"] == "sid-a"
        assert json.loads((own / "acp-chat-state.json").read_text())["sessionId"] == "sid-a"
        # the agent's default chat did not move
        default_state = json.loads((h.sessions_dir / "acp-chat-state.json").read_text())
        assert default_state["sessionId"] == "sid-default"
        assert ("prompt", "sid-default", "for A") not in h.default_client.calls
    finally:
        h.close()


def test_two_chats_alternate_each_on_its_own_session(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a", "sid-b"])
    try:
        for text, chat_id in (("a1", A), ("b1", B), ("a2", A), ("b2", B)):
            assert h.send({"op": "prompt", "text": text, "chatId": chat_id})["ok"]
            _wait(h.chat(chat_id))
        a, b = h.chat(A), h.chat(B)
        assert user_texts(read_lines(a.transcript_path)) == ["a1", "a2"]
        assert user_texts(read_lines(b.transcript_path)) == ["b1", "b2"]
        # one child per chat, each prompting only its own session
        assert [c for c in h.clients[0].calls if c[0] == "prompt"] == [
            ("prompt", "sid-a", "a1"), ("prompt", "sid-a", "a2")]
        assert [c for c in h.clients[1].calls if c[0] == "prompt"] == [
            ("prompt", "sid-b", "b1"), ("prompt", "sid-b", "b2")]
        assert mc.pins == {A: "sid-a", B: "sid-b"}
        listed = {c["chatId"]: c["sessionId"] for c in h.send({"op": "chats"})["chats"]}
        assert listed == {A: "sid-a", B: "sid-b"}
    finally:
        h.close()


def test_daemon_restart_loads_each_pinned_session_and_keeps_its_file(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a", "sid-b"])
    for text, chat_id in (("a1", A), ("b1", B)):
        h.send({"op": "prompt", "text": text, "chatId": chat_id})
        _wait(h.chat(chat_id))
    files = {A: h.chat(A).transcript_path, B: h.chat(B).transcript_path}
    h.close()

    h2 = Harness(tmp_path, mc)  # a new daemon: new pool, new children
    try:
        for text, chat_id in (("b2", B), ("a2", A)):
            assert h2.send({"op": "prompt", "text": text, "chatId": chat_id})["ok"]
            _wait(h2.chat(chat_id))
        loads = [c for client in h2.clients for c in client.calls if c[0] in ("load_session", "new_session")]
        assert loads == [("load_session", "sid-b", str(tmp_path / "work")),
                         ("load_session", "sid-a", str(tmp_path / "work"))]
        assert h2.chat(A).transcript_path == files[A]
        assert user_texts(read_lines(files[A])) == ["a1", "a2"]
        assert user_texts(read_lines(files[B])) == ["b1", "b2"]
        # nothing re-pinned: the id did not change
        assert [c for c in mc.calls if c[0] == "pin"] == [("pin", A, "sid-a"), ("pin", B, "sid-b")]
    finally:
        h2.close()


def test_mc_names_the_session_even_when_the_local_pointer_is_gone(tmp_path):
    mc = FakeMc()
    mc.pins[A] = "sid-a"
    h = Harness(tmp_path, mc)
    try:
        assert h.send({"op": "prompt", "text": "again", "chatId": A})["ok"]
        chat = h.chat(A)
        _wait(chat)
        assert ("load_session", "sid-a", str(tmp_path / "work")) in h.clients[0].calls
        assert not any(c[0] == "new_session" for c in h.clients[0].calls)
        assert chat.transcript_path.name.endswith("_sid-a.jsonl")
    finally:
        h.close()


def test_unknown_chat_is_refused_without_a_child(tmp_path):
    h = Harness(tmp_path, FakeMc(known=()))
    try:
        assert h.send({"op": "prompt", "text": "x", "chatId": A}) == {"ok": False, "error": "chat_unknown"}
        assert h.clients == []
        assert not (h.sessions_dir / ".mc" / "chats" / A / "acp-chat.json").exists()
    finally:
        h.close()


def test_bad_chat_id_never_reaches_a_path(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc)
    try:
        for bad in ("../x", "", 5, "a" * 36):
            assert h.send({"op": "prompt", "text": "x", "chatId": bad}) == {"ok": False, "error": "bad_chat_id"}
        assert mc.calls == [] and h.clients == []
    finally:
        h.close()


def test_the_agents_default_chat_is_the_default_session(tmp_path):
    h = Harness(tmp_path, FakeMc())
    try:
        assert h.send({"op": "prompt", "text": "main", "chatId": DEFAULT_CHAT})["ok"]
        _wait(h.default)
        assert ("prompt", "sid-default", "main") in h.default_client.calls
        assert h.clients == []
    finally:
        h.close()


def test_new_on_a_further_chat_is_refused_its_session_is_pinned(tmp_path):
    h = Harness(tmp_path, FakeMc(), ids=["sid-a"])
    try:
        h.send({"op": "prompt", "text": "x", "chatId": A})
        _wait(h.chat(A))
        assert h.send({"op": "new_session", "chatId": A}) == {"ok": False, "error": "chat_pinned", "chatId": A}
        assert [c for c in h.clients[0].calls if c[0] == "new_session"] == [("new_session", str(tmp_path / "work"))]
        assert h.send({"op": "new_session", "chatId": B}) == {"ok": False, "error": "chat_pinned"}
    finally:
        h.close()


def test_mc_down_resumes_the_local_pointer_and_pins_later(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a"])
    mc.down = True
    try:
        # never opened, MC down: refused, not invented
        refused = h.send({"op": "prompt", "text": "x", "chatId": A})
        assert refused["ok"] is False and refused["error"] == "mc_unreachable"
        mc.down = False
        h.send({"op": "prompt", "text": "a1", "chatId": A})
        _wait(h.chat(A))
    finally:
        h.close()
    mc.pins.clear()   # the pin never reached MC (lost on its side)
    mc.down = True
    h2 = Harness(tmp_path, mc)
    try:
        assert h2.send({"op": "prompt", "text": "a2", "chatId": A})["ok"]
        _wait(h2.chat(A))
        assert ("load_session", "sid-a", str(tmp_path / "work")) in h2.clients[0].calls
        mc.down = False
        assert h2.send({"op": "prompt", "text": "a3", "chatId": A})["ok"]
        _wait(h2.chat(A))
        assert mc.pins == {A: "sid-a"}
    finally:
        h2.close()


def test_a_refused_pin_is_a_visible_card(tmp_path):
    mc = FakeMc()
    mc.conflict = True
    h = Harness(tmp_path, mc, ids=["sid-a"])
    try:
        h.send({"op": "prompt", "text": "x", "chatId": A})
        chat = h.chat(A)
        _wait(chat)
        errors = [l for l in read_lines(chat.transcript_path)
                  if "chat_pin_failed" in json.dumps(l)]
        assert errors, "the refused pin must be a card in the chat"
        pins = [c for c in mc.calls if c[0] == "pin"]
        h.send({"op": "prompt", "text": "y", "chatId": A})
        _wait(chat)
        assert [c for c in mc.calls if c[0] == "pin"] == pins  # one card, not one per message
    finally:
        h.close()


def test_state_of_a_chat_that_is_not_open_starts_nothing(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc)
    try:
        assert h.send({"op": "state", "chatId": A}) == {"ok": True, "chatId": A, "open": False}
        assert h.send({"op": "cancel", "chatId": A}) == {"ok": True}
        assert h.send({"op": "queue_clear", "chatId": A})["ok"] is True
        # a card answer for it: no open card there, and no chat opened for it
        assert h.send({"op": "answer", "id": "el-0123456789ab", "action": "decline",
                       "chatId": A}) == {"ok": False, "error": "chat_not_open"}
        assert h.clients == [] and mc.calls == []
    finally:
        h.close()


def test_the_least_recently_used_idle_chat_gives_way_and_comes_back(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a", "sid-b", "sid-c"], max_open=2)
    try:
        for text, chat_id in (("a1", A), ("b1", B), ("c1", C)):
            assert h.send({"op": "prompt", "text": text, "chatId": chat_id})["ok"]
            _wait(h.chat(chat_id))
        assert h.chat(A) is None and h.clients[0].closed  # A was idle the longest
        assert h.send({"op": "prompt", "text": "a2", "chatId": A})["ok"]
        _wait(h.chat(A))
        assert ("load_session", "sid-a", str(tmp_path / "work")) in h.clients[3].calls
        assert user_texts(read_lines(h.chat(A).transcript_path)) == ["a1", "a2"]
    finally:
        h.close()


@pytest.mark.parametrize("said, number", [("", 6), ("0", 6), ("-1", 6), ("many", 6), ("2", 2)])
def test_the_number_of_open_chats(tmp_path, monkeypatch, said, number):
    monkeypatch.setenv("OMP_ACP_CHAT_MAX_OPEN", said)
    monkeypatch.setattr(acp_chat_pool, "DEFAULT_MAX_OPEN", 6)
    h = Harness(tmp_path, FakeMc())
    try:
        assert acp_chat_pool.build_pool(h.default, mc=FakeMc())._max_open == number
    finally:
        h.close()


def test_all_chats_busy_refuses_instead_of_dropping(tmp_path):
    mc = FakeMc()
    gate = threading.Event()
    h = Harness(tmp_path, mc, ids=["sid-a", "sid-b"], max_open=1)
    try:
        h.send({"op": "prompt", "text": "a1", "chatId": A})
        _wait(h.chat(A))
        h.clients[0].turns.append({"gate": gate})
        h.send({"op": "prompt", "text": "a2", "chatId": A})
        assert h.send({"op": "prompt", "text": "b1", "chatId": B}) == {
            "ok": False, "error": "chats_busy", "limit": 1, "chats": [A]}
        gate.set()
        _wait(h.chat(A))
    finally:
        gate.set()
        h.close()


# ── critic round (19.11.): load failure, slow open, eviction race ─────────


def _cards(path, code):
    return [line for line in read_lines(path) if code in json.dumps(line)]


def test_a_pinned_session_that_cannot_load_is_never_replaced(tmp_path):
    """MC refuses a second id for a pinned chat (`already_pinned`): a new
    session would never reach this chat. No `session/new`, a card in the
    chat's own copy, MC's pin unchanged — and the same on every retry."""
    mc = FakeMc()
    mc.pins[A] = "sid-a"
    h = Harness(tmp_path, mc, ids=["sid-a2", "sid-a3"])
    h.load_raises = RuntimeError("session file gone")
    try:
        for attempt in range(2):
            assert h.send({"op": "prompt", "text": f"x{attempt}", "chatId": A})["ok"]
            assert h.chat(A) is None  # it did not open
        news = [c for client in h.clients for c in client.calls if c[0] == "new_session"]
        assert news == []
        assert mc.pins == {A: "sid-a"} and not any(c[0] == "pin" for c in mc.calls)
        copy = next((h.sessions_dir / ".mc").glob("*_sid-a.jsonl"))
        assert len(_cards(copy, "chat_load_failed")) == 2
        assert all(client.closed for client in h.clients)
        # nothing went to the agent's main chat
        assert not any(c[0] == "prompt" for c in h.default_client.calls)
    finally:
        h.close()


def test_a_child_restart_whose_load_fails_opens_no_new_session(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a", "sid-x"])
    try:
        h.send({"op": "prompt", "text": "a1", "chatId": A})
        chat = h.chat(A)
        _wait(chat)
        h.load_raises = RuntimeError("omp lost the file")
        assert chat._restart_child() is False
        assert not any(c[0] == "new_session" for c in h.clients[-1].calls)
        assert mc.pins == {A: "sid-a"}
        assert _cards(chat.transcript_path, "chat_load_failed")
        # the next message drops the dead chat and tries to open it again
        assert h.send({"op": "prompt", "text": "a2", "chatId": A})["ok"]
        h.chat(A)
        assert not any(c[0] == "new_session" for c in h.clients[-1].calls)
    finally:
        h.close()


class SlowClient(FakeClient):
    """`initialize` takes seconds, like a real omp child connecting MCP."""

    delay = 2.0

    def initialize(self, timeout=30.0):
        time.sleep(self.delay)
        return super().initialize(timeout)


def test_opening_a_chat_never_holds_the_request_or_the_pool(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a"], client_class=SlowClient)
    try:
        t0 = time.monotonic()
        answer = h.send({"op": "prompt", "text": "first", "chatId": A})
        assert time.monotonic() - t0 < 1.0, "the backend waits 10 s at most"
        assert answer == {"ok": True, "chatId": A, "opening": True, "queued": True}
        t1 = time.monotonic()
        listed = h.send({"op": "chats"})
        assert time.monotonic() - t1 < 1.0
        assert listed["chats"] == [{"chatId": A, "sessionId": None, "busy": False, "opening": True}]
        assert h.send({"op": "state", "chatId": A}) == {"ok": True, "chatId": A, "open": False, "opening": True}
        # a second message while it opens waits its turn, nothing is dropped
        assert h.send({"op": "prompt", "text": "second", "chatId": A})["opening"] is True
        chat = h.chat(A)
        assert chat is not None
        _wait(chat)
        _wait(chat)
        prompts = [c for c in h.clients[0].calls if c[0] == "prompt"]
        assert prompts == [("prompt", "sid-a", "first"), ("prompt", "sid-a", "second")]
        assert user_texts(read_lines(chat.transcript_path)) == ["first", "second"]
    finally:
        h.close()


class BrokenClient(FakeClient):
    def initialize(self, timeout=30.0):
        raise RuntimeError("omp did not answer initialize")


class DeadClient(FakeClient):
    """The program does not start, until somebody mends it."""

    broken = True

    def initialize(self, timeout=30.0):
        if DeadClient.broken:
            raise acp_client.ACPTimeout("no response for initialize within 30s")


@pytest.fixture
def outage(tmp_path, monkeypatch):
    monkeypatch.setattr(DeadClient, "broken", True)
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.1, 0.1, 0.1))
    monkeypatch.setattr(acp_chat_pool, "WRITTEN_AGAIN_S", 0.1)
    monkeypatch.setattr(acp_chat, "ASKED_AGAIN_S", 0.0)
    h = Harness(tmp_path, FakeMc(), client_class=DeadClient)
    h.pauses = lambda *s: monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", s)
    h.say = lambda text, **k: h.send({"op": "prompt", "text": text, "chatId": A, "messageId": f"m-{text}", **k})
    h.of = lambda text: h.send({"op": "delivery", "messageId": f"m-{text}", "chatId": A})["delivery"]
    yield h
    h.close()


def _soon(what, seconds=5):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        time.sleep(0.01)
    return what()


def test_messages_of_a_new_chat_wait_for_the_end_of_an_outage(outage):
    for text in ("one", "two", "three"):
        assert outage.say(text)["ok"]
    assert _soon(lambda: len(outage.clients) >= 2)
    DeadClient.broken = False
    chat = outage.chat(A)
    assert _soon(lambda: user_texts(read_lines(chat.transcript_path)) == ["one", "two", "three"]), "in order, by themselves"
    _wait(chat)
    assert _cards(outage.default.transcript_path, "chat_open_failed") == []
    assert all(c.closed for c in outage.clients[:-1]), "no half-started program is left"


def _why(outage):
    return json.loads(outage.default.state_file.read_text())["chatsNotOpen"].get(A)


def test_a_new_chat_says_why_it_waits_and_until_when(outage):
    outage.pauses(60, 60)
    outage.say("one")
    assert _soon(lambda: _why(outage))
    first = _why(outage)
    assert first["code"] == "process_exit" and first["since"] < first["nextTry"]
    outage.say("two")
    assert _soon(lambda: len(outage.clients) == 2 and outage.clients[1].closed)
    assert _soon(lambda: _why(outage)["nextTry"]) and _why(outage)["since"] == first["since"], "since the first try"
    DeadClient.broken = False
    outage.say("three")
    assert outage.chat(A) is not None and _why(outage) is None


def _opens(outage):
    return outage.send({"op": "open", "chatId": A})


def test_a_new_chat_is_tried_again_when_somebody_asks_for_it(outage):
    outage.pauses(60, 60, 60)
    nothing = {"ok": False, "error": "nothing_to_open", "chatId": A}
    assert {**_opens(outage), "chatId": A} == nothing, "nobody has written there"
    outage.say("one")
    assert _soon(lambda: _why(outage))
    first = len(outage.clients)
    for n in (1, 2):
        assert _opens(outage) == {"ok": True, "chatId": A}
        assert _soon(lambda n=n: len(outage.clients) == first + n and outage.clients[-1].closed and _why(outage)["nextTry"])
        time.sleep(0.05)
    time.sleep(0.2)
    assert len(outage.clients) == first + 2, "each time one"
    DeadClient.broken = False
    assert _opens(outage)["ok"]
    chat = outage.chat(A)
    _wait(chat)
    assert user_texts(read_lines(chat.transcript_path)) == ["one"] and _opens(outage) == nothing


@pytest.mark.parametrize("when", ["initialize", "close"])
def test_asked_while_a_new_chat_is_being_tried_and_fails_one_more_follows(outage, monkeypatch, when):
    """While the program starts, and while the failed one still closes."""
    outage.pauses(60, 60, 60)
    gate, at_it, real = threading.Event(), threading.Event(), getattr(DeadClient, when)
    monkeypatch.setattr(DeadClient, when, lambda self, *a, **kw: (at_it.set(), gate.wait(5), real(self, *a, **kw))[2])
    outage.say("one")
    assert at_it.wait(5)
    assert _opens(outage)["ok"] and _opens(outage)["ok"]
    gate.set()
    assert _soon(lambda: len(outage.clients) == 2 and (_why(outage) or {}).get("nextTry"))
    time.sleep(0.3)
    assert len(outage.clients) == 2


def test_asking_in_a_new_chat_uses_up_no_try_and_makes_no_storm(outage, monkeypatch):
    monkeypatch.setattr(acp_chat, "ASKED_AGAIN_S", 0.4)
    outage.pauses(60)  # one by itself, then it would be given up
    outage.say("one")
    for n in range(1, 4):
        assert _soon(lambda n=n: len(outage.clients) == n and (_why(outage) or {}).get("nextTry"))
        assert all(_opens(outage)["ok"] for _ in range(10))
        time.sleep(0.1)
        assert len(outage.clients) == n
    assert _soon(lambda: len(outage.clients) == 4) and _why(outage)["code"] == "process_exit"


def test_asked_during_the_last_try_of_a_new_chat_one_more_follows(outage, monkeypatch):
    outage.pauses()
    gate, at_it, real = threading.Event(), threading.Event(), DeadClient.initialize
    monkeypatch.setattr(DeadClient, "initialize", lambda self, **kw: (at_it.set(), gate.wait(5), real(self))[2])
    outage.say("one")
    assert at_it.wait(5) and _opens(outage)["ok"]
    gate.set()
    assert outage.chat(A) is None and len(outage.clients) == 2 and _why(outage)["code"] == "chat_open_failed"


def test_a_try_of_a_new_chat_that_comes_by_itself_sooner_stays(outage, monkeypatch):
    monkeypatch.setattr(acp_chat, "ASKED_AGAIN_S", 30.0)
    outage.pauses(0.3, 60)
    outage.say("one")
    assert _soon(lambda: _why(outage)) and _opens(outage)["ok"]
    assert _soon(lambda: len(outage.clients) == 2, 2)


def test_a_stop_in_a_new_chat_is_the_end_of_what_was_asked(outage, monkeypatch):
    monkeypatch.setattr(acp_chat, "ASKED_AGAIN_S", 0.3)
    monkeypatch.setattr(acp_chat_pool, "WRITTEN_AGAIN_S", 1.5)
    outage.pauses(60, 60)
    outage.say("one")
    assert _soon(lambda: _why(outage)) and _opens(outage)["ok"]
    outage.send({"op": "cancel", "chatId": A})
    time.sleep(0.5)
    outage.say("two")
    time.sleep(0.3)
    assert len(outage.clients) == 1, "a written message has its own pause"


def test_asking_does_not_undo_a_stop_in_a_new_chat(outage):
    outage.pauses(60, 60)
    outage.say("one")
    assert _soon(lambda: _why(outage))
    outage.send({"op": "cancel", "chatId": A})
    tried = len(outage.clients)
    assert _opens(outage)["error"] == "nothing_to_open"
    time.sleep(0.2)
    assert len(outage.clients) == tried and outage.of("one")["state"] != "ended"


def test_a_new_chat_that_was_given_up_says_so_until_somebody_writes(outage, tmp_path, monkeypatch):
    outage.say("zero")
    assert outage.chat(A) is None and _why(outage)["nextTry"] is None
    gate, real = threading.Event(), DeadClient.initialize
    monkeypatch.setattr(DeadClient, "initialize", lambda self, **kw: (gate.wait(5), real(self))[1])
    outage.say("one")
    assert _soon(lambda: _why(outage) is None), "it is being tried"
    gate.set()
    assert outage.chat(A) is None
    assert (_why(outage)["code"], _why(outage)["nextTry"]) == ("chat_open_failed", None)
    again = acp_chat.ChatSession(client_factory=lambda: FakeClient(session_result=dict(SESSION_RESULT)), cwd=str(tmp_path / "work"),
                                 state_dir=outage.sessions_dir, sessions_dir=outage.sessions_dir)
    outage.default.close()
    again.start()
    assert again.state()["chatsNotOpen"][A]["code"] == "chat_open_failed", "a new daemon knows it too"
    again.close()


def test_what_became_of_the_messages_is_on_record_before_the_chat_says_it_gave_up(outage, tmp_path, monkeypatch):
    """Whoever reads the note asks after the messages at once: by then the
    program must say they are lost, not that they wait."""
    import acp_chat_delivery

    heard = []
    real = acp_chat.ChatSession.note_not_open

    def note(self, chat_id, facts):
        if facts and facts.get("code") == "chat_open_failed":
            heard.append({m: (row or {}).get("state") for m in ("m-one", "m-two")
                          for row in [next(filter(None, (acp_chat_delivery.DeliveryLedger(p).get(m)
                                                         for p in tmp_path.rglob(acp_chat_delivery.FILENAME))), None)]})
        return real(self, chat_id, facts)

    monkeypatch.setattr(acp_chat.ChatSession, "note_not_open", note)
    outage.say("one")
    outage.say("two")
    assert _soon(lambda: heard)
    assert heard == [{"m-one": "lost", "m-two": "lost"}]
    assert (outage.of("one")["state"], outage.of("two")["state"]) == ("lost", "lost")


def test_a_stop_in_a_new_chat_is_said_at_once(outage):
    outage.pauses(60)
    outage.say("one")
    assert _soon(lambda: (_why(outage) or {}).get("nextTry"))
    outage.send({"op": "cancel", "chatId": A})
    assert _soon(lambda: _why(outage)["nextTry"] is None)


def test_what_waited_in_a_new_chat_is_lost_with_the_daemon(outage, tmp_path):
    """It was killed and could say nothing."""
    said = json.loads(outage.default.state_file.read_text())
    outage.default.close()
    outage.default.state_file.write_text(json.dumps({**said, "chatsNotOpen": {A: {
        "since": "2026-12-23T12:00:00Z", "code": "process_exit", "nextTry": "2026-12-23T12:00:15Z"}, B: "junk"}}))
    again = acp_chat.ChatSession(client_factory=lambda: FakeClient(session_result=dict(SESSION_RESULT)), cwd=str(tmp_path / "work"),
                                 state_dir=outage.sessions_dir, sessions_dir=outage.sessions_dir)
    again.start()
    assert again.state()["chatsNotOpen"] == {A: {"since": "2026-12-23T12:00:00Z", "code": "chat_open_failed", "nextTry": None}}
    again.close()


def test_an_outage_of_a_new_chat_that_does_not_end_is_said_once(outage):
    outage.say("one")
    assert outage.chat(A) is None and len(outage.clients) == 4
    assert len(_cards(outage.default.transcript_path, "chat_open_failed")) == 1
    assert (outage.of("one")["state"], outage.say("one")["ok"]) == ("lost", True), "and it can be sent again"


def test_a_program_that_answers_no_is_no_outage(outage, monkeypatch):
    def refuses(self, timeout=30.0):
        raise acp_client.ACPError("initialize failed: no such model (code -32602)")

    monkeypatch.setattr(DeadClient, "initialize", refuses)
    outage.pauses(60)
    outage.say("one")
    assert outage.chat(A) is None and len(outage.clients) == 1
    assert len(_cards(outage.default.transcript_path, "chat_open_failed")) == 1


def test_a_chat_is_given_up_only_when_all_of_it_is_said(outage, monkeypatch):
    """Whoever finds it not open finds why, the card, and what became of the
    message, at any moment."""
    def refuses(self, timeout=30.0):
        raise acp_client.ACPError("initialize failed: no such model (code -32602)")

    def slowly(name):
        real = getattr(outage.default, name)
        monkeypatch.setattr(outage.default, name, lambda *a, **k: (time.sleep(0.1), real(*a, **k))[1])

    monkeypatch.setattr(DeadClient, "initialize", refuses)
    slowly("note_not_open")
    slowly("_emit_error")
    outage.say("one")
    assert _soon(lambda: not any(c["chatId"] == A for c in outage.pool.open_chats()))
    assert _why(outage)["code"] == "chat_open_failed"
    assert len(_cards(outage.default.transcript_path, "chat_open_failed")) == 1
    assert outage.of("one")["state"] == "lost"


def test_what_cannot_be_said_does_not_keep_the_place(outage, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(DeadClient, "initialize", broken)
    monkeypatch.setattr(outage.pool, "_report_open_failed", broken)
    outage.pauses(60)
    outage.say("one")
    outage.pool.close()
    assert _soon(lambda: not outage.pool._opening)


def test_a_program_that_ends_while_it_starts_is_an_outage(outage, monkeypatch):
    def ends(self, timeout=30.0):
        if DeadClient.broken:
            self._proc = SimpleNamespace(poll=lambda: 1)
            raise acp_client.ACPError("omp acp child exited (code 1)")

    monkeypatch.setattr(DeadClient, "initialize", ends)
    outage.say("one")
    assert _soon(lambda: len(outage.clients) >= 2)
    DeadClient.broken = False
    assert outage.chat(A) is not None


def test_a_program_that_starts_and_opens_nothing_is_not_left_behind(outage, monkeypatch):
    DeadClient.broken = False
    real = DeadClient.new_session

    def silent(self, *a, **kw):
        if len(outage.clients) < 3:
            raise acp_client.ACPTimeout("no response for session/new within 60s")
        return real(self, *a, **kw)

    monkeypatch.setattr(DeadClient, "new_session", silent)
    outage.say("one")
    assert outage.chat(A) is not None and [c.closed for c in outage.clients] == [True, True, False]


def test_a_further_message_tries_a_new_chat_at_once(outage):
    outage.pauses(60)
    outage.say("one")
    assert _soon(lambda: len(outage.clients) == 1 and outage.clients[0].closed)
    DeadClient.broken = False
    outage.say("two")
    chat = outage.chat(A)
    assert chat is not None and _soon(lambda: user_texts(read_lines(chat.transcript_path)) == ["one", "two"])


def test_who_writes_on_uses_up_no_tries(outage, monkeypatch):
    """Eight messages within a second."""
    monkeypatch.setattr(acp_chat_pool, "WRITTEN_AGAIN_S", 1.0)
    outage.pauses(60)
    for i in range(8):
        assert outage.say(f"t{i}")["ok"]
        time.sleep(0.05)
    assert len(outage.clients) == 1, "not a start for each of them"
    assert _soon(lambda: len(outage.clients) == 2) and outage.pool._opening
    DeadClient.broken = False
    outage.say("last")
    chat = outage.chat(A)
    assert _soon(lambda: user_texts(read_lines(chat.transcript_path)) == [f"t{i}" for i in range(8)] + ["last"])


@pytest.mark.parametrize("ops", [("queue_clear", "cancel"), ("cancel", "queue_clear")])
def test_the_message_of_a_deleted_chat_never_runs(outage, ops):
    """What MC sends when a chat is deleted."""
    outage.pauses(0.3, 60)
    outage.say("one")
    assert _soon(lambda: len(outage.clients) == 1 and outage.clients[0].closed)
    said = {op: outage.send({"op": op, "chatId": A}) for op in ops}
    assert [d["text"] for d in said["queue_clear"]["dropped"]] == ["one"] and said["cancel"]["ok"]
    DeadClient.broken = False
    assert _soon(lambda: not outage.pool._opening)
    time.sleep(0.5)
    assert outage.pool.get(A) is None and outage.of("one")["reason"] == "withdrawn"


def test_a_stop_holds_what_waits_in_a_new_chat_until_somebody_writes(outage):
    outage.pauses(0.3, 60)
    outage.say("one")
    assert _soon(lambda: len(outage.clients) == 1 and outage.clients[0].closed)
    assert outage.send({"op": "cancel", "chatId": A})["ok"]
    assert _soon(lambda: _why(outage) and _why(outage)["nextTry"] is None) and _why(outage)["code"] == "process_exit", "held, not given up"
    DeadClient.broken = False
    time.sleep(0.5)
    assert outage.pool._opening and len(outage.clients) == 1
    assert outage.say("wake-up", origin="nudge")["ok"]
    time.sleep(0.3)
    assert outage.send({"op": "config", "id": "thinking", "value": "low", "chatId": A})["ok"]
    time.sleep(0.3)
    assert len(outage.clients) == 1, "MC's words set nothing going, nor does a setting"
    outage.say("two", origin="operator")
    chat = outage.chat(A)
    assert _soon(lambda: user_texts(read_lines(chat.transcript_path))[:1] == ["one"])
    _wait(chat)
    assert chat.state()["queue"] == []


def test_a_stop_while_the_program_starts_after_all_holds_too(outage, monkeypatch):
    gate, begun, real = threading.Event(), threading.Event(), DeadClient.initialize
    DeadClient.broken = False
    monkeypatch.setattr(DeadClient, "initialize", lambda self, **kw: (begun.set(), gate.wait(5), real(self))[2])
    for text in ("one", "two"):
        outage.say(text)
    assert begun.wait(5) and outage.send({"op": "cancel", "chatId": A})["ok"]
    gate.set()
    chat = outage.chat(A)
    time.sleep(0.2)
    assert [j["text"] for j in chat.state()["queue"]] == ["one", "two"] and not chat.state()["busy"]
    outage.say("three")
    assert _soon(lambda: user_texts(read_lines(chat.transcript_path)) == ["one", "two", "three"])


@pytest.mark.parametrize("exc, waits", [(OSError(12, "Cannot allocate memory"), True), (OSError(35, "Resource temporarily unavailable"), None),
                                        (FileNotFoundError(2, "omp"), False)])
def test_a_full_machine_is_an_outage_and_a_missing_program_is_none(outage, monkeypatch, exc, waits):
    def no(self):
        if DeadClient.broken:
            raise exc

    monkeypatch.setattr(DeadClient, "_ensure_process", no, raising=False)
    outage.say("one")
    if waits is None:  # the number has another meaning on another system
        waits = exc.errno in acp_chat._MACHINE_FULL
    assert _soon(lambda: len(outage.clients) >= 2, 0.6) == waits
    DeadClient.broken = False
    assert (outage.chat(A) is not None) == waits


def test_a_chat_in_which_messages_wait_keeps_its_place(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (60,))
    monkeypatch.setattr(DeadClient, "broken", False)
    h = Harness(tmp_path, FakeMc(), client_class=DeadClient, max_open=1)
    try:
        h.send({"op": "prompt", "text": "hello", "chatId": A})
        chat = h.chat(A)
        _wait(chat)
        monkeypatch.setattr(DeadClient, "broken", True)
        monkeypatch.setattr(chat, "_client_alive", lambda: False)
        for text in ("fails", "waits"):
            h.send({"op": "prompt", "text": text, "chatId": A})
            _wait(chat)
        assert h.send({"op": "prompt", "text": "other", "chatId": B}) == {"ok": False, "error": "chats_busy", "limit": 1, "chats": [A]}
        assert h.pool.get(A) is chat and [j["text"] for j in chat.state()["queue"]] == ["waits"]
        h.send({"op": "cancel", "takeBack": True, "chatId": A})
        assert h.send({"op": "prompt", "text": "other", "chatId": B})["ok"], "taken back, the place is free"
    finally:
        h.close()


def test_held_chats_that_are_written_in_at_once_take_their_places_at_once(tmp_path, monkeypatch):
    """Two places and four held chats: only two get a program."""
    ids = [f"{i}aaaaaaa-0000-4000-8000-00000000000{i}" for i in range(1, 5)]
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (60,))
    monkeypatch.setattr(acp_chat_pool, "WRITTEN_AGAIN_S", 0.3)
    monkeypatch.setattr(DeadClient, "broken", True)
    h = Harness(tmp_path, FakeMc(known=ids), client_class=DeadClient, max_open=2)
    try:
        for i in ids:
            assert h.send({"op": "prompt", "text": "held", "chatId": i})["ok"]
            h.send({"op": "cancel", "chatId": i})
            assert _soon(lambda: h.pool._opening[i].resting)
        said = [h.send({"op": "prompt", "text": "go", "chatId": i}) for i in ids]
        assert [x["ok"] for x in said] == [True, True, False, False] and said[2]["chats"] == ids[:2]
    finally:
        h.close()


@pytest.mark.parametrize("opened", [True, False])
def test_a_held_chat_without_a_program_takes_no_place(tmp_path, monkeypatch, opened):
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (60,))
    monkeypatch.setattr(acp_chat_pool, "WRITTEN_AGAIN_S", 0.1)
    monkeypatch.setattr(DeadClient, "broken", not opened)
    h = Harness(tmp_path, FakeMc(), client_class=DeadClient, max_open=1)
    say = lambda chat, text: h.send({"op": "prompt", "text": text, "chatId": chat, "messageId": f"m-{text}"})  # noqa: E731
    full = lambda chat: {"ok": False, "error": "chats_busy", "limit": 1, "chats": [chat]}  # noqa: E731
    try:
        if opened:
            say(A, "hello")
            _wait(h.chat(A))
            monkeypatch.setattr(DeadClient, "broken", True)
            monkeypatch.setattr(h.chat(A), "_client_alive", lambda: False)
            for text in ("fails", "waits"):
                say(A, text)
                _wait(h.chat(A))
        else:
            say(A, "waits")
            assert _soon(lambda: h.clients and h.clients[0].closed)
        assert say(B, "other") == full(A), "it is tried again soon, so it needs its place"
        h.send({"op": "cancel", "chatId": A})
        assert _soon(lambda: say(B, "other")["ok"])
        monkeypatch.setattr(DeadClient, "broken", False)
        gate = threading.Event()
        if h.chat(B) is None:  # it was tried while nothing opened
            assert say(B, "again")["ok"] and h.chat(B) is not None
        _wait(h.chat(B))
        h.chat(B)._client.turns.append({"gate": gate})
        say(B, "long")
        assert say(A, "now") == full(B), "somebody else has the place"
        assert h.send({"op": "delivery", "messageId": "m-waits", "chatId": A})["delivery"]["state"] in ("queued", "starting")
        gate.set()
        _wait(h.chat(B))
        assert say(A, "now")["ok"], "B is at rest and makes room"
        if opened:
            monkeypatch.setattr(h.pool.get(A), "_client_alive", lambda: True)
        assert _soon(lambda: user_texts(read_lines(h.chat(A).transcript_path))[-2:] == ["waits", "now"])
    finally:
        h.close()


def test_a_held_chat_with_a_program_keeps_its_place(tmp_path):
    """Its program is not ended for another chat."""
    h, gate = Harness(tmp_path, FakeMc(), max_open=1), threading.Event()
    try:
        h.send({"op": "prompt", "text": "hello", "chatId": A})
        chat = h.chat(A)
        _wait(chat)
        chat._client.turns.append({"gate": gate})
        h.send({"op": "prompt", "text": "long", "chatId": A})
        h.send({"op": "prompt", "text": "waits", "mode": "queue", "chatId": A})
        h.send({"op": "cancel", "chatId": A})
        gate.set()
        _wait(chat)
        assert [j["text"] for j in chat.state()["queue"]] == ["waits"]
        assert h.send({"op": "prompt", "text": "other", "chatId": B})["error"] == "chats_busy" and h.pool.get(A) is chat
    finally:
        gate.set()
        h.close()


def test_a_chat_at_rest_whose_program_has_ended_makes_room(tmp_path):
    """Nothing waits in it, so nobody has to keep it."""
    h = Harness(tmp_path, FakeMc(), max_open=1)
    try:
        for chat_id in (A, B, C):
            assert h.send({"op": "prompt", "text": "hello", "chatId": chat_id})["ok"]
            chat = h.chat(chat_id)
            _wait(chat)
            chat._client_alive = lambda: False
            assert list(h.pool._chats) == [chat_id]
    finally:
        h.close()


@pytest.mark.parametrize("how", ["taken back", "the daemon ends"])
def test_a_new_chat_in_an_outage_does_not_go_on_for_nothing(outage, how):
    outage.pauses(60)
    outage.say("one")
    assert _soon(lambda: len(outage.clients) == 1 and outage.clients[0].closed)
    if how == "taken back":
        assert outage.send({"op": "withdraw", "messageId": "m-one", "chatId": A})["ok"]
    else:
        outage.pool.close()
    assert _soon(lambda: not outage.pool._opening), "its place is free"
    cards = _cards(outage.default.transcript_path, "chat_open_failed")
    assert _why(outage) is None if how == "taken back" else (_why(outage)["code"], _why(outage)["nextTry"]) == ("chat_open_failed", None)
    assert len(outage.clients) == 1 and len(cards) == (0 if how == "taken back" else 1), "a message nobody took back is named"


def test_a_chat_that_cannot_open_says_so_with_the_text_to_send_again(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, client_class=BrokenClient)
    try:
        assert h.send({"op": "prompt", "text": "lost?", "chatId": A})["ok"]
        assert h.chat(A) is None
        # no session of its own yet: the card stands in the agent's main chat
        cards = _soon(lambda: _cards(h.default.transcript_path, "chat_open_failed"))
        assert cards and "lost?" in json.dumps(cards[0])
        assert mc.pins == {}
        # the next message tries again
        assert h.send({"op": "prompt", "text": "again", "chatId": A})["ok"]
        h.chat(A)
        assert len(h.clients) == 2
    finally:
        h.close()


def test_a_chat_in_use_is_never_closed_to_make_room(tmp_path):
    """Eviction and use are one step: a chat with an op in flight is not idle."""
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a", "sid-b"], max_open=1)
    try:
        h.send({"op": "prompt", "text": "a1", "chatId": A})
        chat = h.chat(A)
        _wait(chat)
        with h.pool._lock:
            chat.inflight += 1  # an op of A between lookup and dispatch
        assert h.send({"op": "prompt", "text": "b1", "chatId": B}) == {
            "ok": False, "error": "chats_busy", "limit": 1, "chats": [A]}
        assert not h.clients[0].closed
        with h.pool._lock:
            chat.inflight -= 1
        assert h.send({"op": "prompt", "text": "b1", "chatId": B})["ok"]
        assert h.chat(B) is not None and h.clients[0].closed
    finally:
        h.close()


# ── what a new chat begins with ──────────────────────────────────────────


def _settings(options):
    return {o["id"]: o.get("currentValue") for o in options}


def test_the_agents_state_says_what_a_new_chat_begins_with(tmp_path):
    """MC shows model, thinking level and modes of a chat nobody has written
    to. The agent's own chat may be set to something else by then."""
    h = Harness(tmp_path, FakeMc(), ids=["sid-a", "sid-b"])
    mirror = h.default.state_file
    try:
        assert _settings(json.loads(mirror.read_text())["newChat"]) == {"thinking": "medium", "model": "model-a"}
        h.default.config("thinking", "high")
        assert _settings(h.default.state()["configOptions"])["thinking"] == "high"
        assert _settings(h.default.state()["newChat"])["thinking"] == "medium"
        h.default.note_new_chat([])
        assert json.loads(mirror.read_text())["newChat"] == [], "MC reads the file, and an idle chat writes nothing else"
        h.send({"op": "prompt", "chatId": A, "text": "hi"})
        _wait(h.chat(A))
        assert _settings(json.loads(mirror.read_text())["newChat"]) == {"thinking": "medium", "model": "model-a"}
        h.chat(A).config("thinking", "off")
        assert _settings(h.default.state()["newChat"])["thinking"] == "medium", "that chat's own business"
    finally:
        h.close()


def test_a_chat_that_goes_on_says_nothing_about_new_ones(tmp_path):
    mc = FakeMc()
    h = Harness(tmp_path, mc, ids=["sid-a"])
    try:
        h.send({"op": "prompt", "chatId": A, "text": "hi"})
        _wait(h.chat(A))
    finally:
        h.close()
    again = Harness(tmp_path, mc)
    try:
        assert _settings(again.default.state()["newChat"])["thinking"] == "medium", "a restart keeps it"
        again.default.note_new_chat([])
        again.send({"op": "prompt", "chatId": A, "text": "more"})
        _wait(again.chat(A))
        assert again.default.state()["newChat"] == []
    finally:
        again.close()
