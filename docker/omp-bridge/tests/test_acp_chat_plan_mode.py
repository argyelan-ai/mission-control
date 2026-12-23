#!/usr/bin/env python3
"""Plan mode holds. omp forgets it whenever a session is opened again (18.14.2,
tried): a child that died, a daemon that started anew. The agent then acted
where the operator wanted a plan. So the daemon remembers it, sets it again,
and gives the agent no message before the agent itself has said that it is on.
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
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import acp_chat  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import FakeClient, entries_of_type, read_lines  # noqa: E402
from test_acp_chat_many_chats import A, B, FakeMc, Harness  # noqa: E402

LOST = acp_client.ACPError("omp acp child exited (code -9)")


class Omp(FakeClient):
    """A child that knows its sessions' modes and forgets them with itself."""

    #: How it takes `mode`: "yes", "no" (an error), "silent" (no word of it),
    #: "lies" (it answers, and stays as it was), "push" (says it by itself).
    takes = "yes"
    loads_in = 0.0

    def load_session(self, *a, **kw):
        time.sleep(self.loads_in)
        return super().load_session(*a, **kw)

    def __init__(self, sid="sid-1", **kw):
        super().__init__(session_result={"sessionId": sid, "configOptions": self.options("default", "high")}, **kw)
        self.now = {"mode": "default", "thinking": "high", "model": "mc/a"}
        self._proc = SimpleNamespace(poll=lambda: None, kill=lambda: None)
        self.ran_in: list[tuple[str, str]] = []

    @staticmethod
    def options(mode, thinking, model="mc/a"):
        def row(name, category, value, *values):
            return {"id": name, "category": category, "currentValue": value, "options": [{"value": v, "name": v} for v in values]}
        return [row("mode", "mode", mode, "default", "plan"), row("model", "model", model, "mc/a", "mc/b"),
                row("thinking", "thought_level", thinking, "low", "high")]

    def dies(self):
        self._proc = SimpleNamespace(poll=lambda: -9, kill=lambda: None)

    def says(self, mode):
        self.now["mode"] = mode
        self.fire({"sessionId": "sid-1", "update": {"sessionUpdate": "current_mode_update", "currentModeId": mode}})

    def set_config_option(self, session_id, key, value, timeout=30.0):
        self.calls.append(("set_config_option", session_id, key, value))
        if self._proc.poll() is not None:
            raise LOST
        if key == "mode" and self.takes != "yes":
            if self.takes == "no":
                raise acp_client.ACPError("no")
            if self.takes == "push":
                self.says(value)
            if self.takes != "lies":
                return {}
        else:
            self.now[key] = value
        return {"configOptions": self.options(self.now["mode"], self.now["thinking"], self.now["model"])}

    def prompt(self, session_id, text, timeout=600.0):
        if self._proc.poll() is not None:
            raise LOST
        self.ran_in.append((text, self.now["mode"]))
        self.turns = self.turns or [{"chunks": ["ok"]}]
        return super().prompt(session_id, text, timeout)


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """The agent's own chat; `chat.child()` is the child it runs now."""
    monkeypatch.setattr(acp_chat, "MODE_WORD_S", 0.05)
    children: list[Omp] = []
    selector = ["mc/a"]
    open_ = []

    def make():
        time.sleep(where.slow)
        children.append(Omp())
        children[-1].takes, children[-1].loads_in = where.takes, where.slow
        return children[-1]

    def start():
        folder = tmp_path / "s"
        sess = acp_chat.ChatSession(client_factory=make, cwd=str(tmp_path), state_dir=folder, sessions_dir=folder,
                                    model="mc/a", model_resolver=lambda: selector[0])
        sess.start()
        open_.append(sess)
        where.sess = sess
        return sess

    def again():
        where.sess.close()
        return start()

    def send(text="go", **kw):
        where.sess.prompt(text, **kw)
        assert where.sess.wait_idle(5)
        return [x for c in children for x in c.ran_in if x[0] == text]

    def value(name):
        return next(o["currentValue"] for o in where.sess.state()["configOptions"] if o["id"] == name)

    def cards():
        return [x["data"] for x in entries_of_type(read_lines(where.sess.transcript_path), "custom_message", "chat_error")]

    def modes():
        return [x["data"]["modeId"] for x in entries_of_type(read_lines(where.sess.transcript_path), "custom", "acp-mode")]

    where = SimpleNamespace(takes="yes", slow=0, start=start, again=again, send=send, value=value, cards=cards, modes=modes,
                            child=lambda: children[-1], children=children, selector=selector,
                            file=tmp_path / "s" / "acp-chat.json", mirror=tmp_path / "s" / "acp-chat-state.json")
    start()
    yield where
    for sess in open_:
        sess.close()


def test_a_child_that_died_while_the_chat_rested(chat):
    assert chat.sess.config("mode", "plan")["ok"]
    chat.child().dies()
    assert chat.send() == [("go", "plan")] and len(chat.children) == 2 and chat.value("mode") == "plan"


def test_a_daemon_that_starts_anew(chat):
    chat.sess.config("mode", "plan")
    held = json.loads(chat.file.read_text())
    assert held["sessionId"] == "sid-1" and held["choices"]["mode"] == "plan", "the pointer stays beside it"
    chat.again()
    assert chat.value("mode") == "plan", "set at once, not only with the first message"
    assert chat.send() == [("go", "plan")]


def test_a_child_that_dies_between_the_mode_and_the_message(chat):
    """It dies right before the message, and a live child does not know the
    session any more: the second try is asked again too."""
    chat.sess.config("mode", "plan")
    first, real = chat.child(), chat.child().prompt

    def gone(*a, **kw):
        first.prompt = real
        raise acp_client.ACPError("Resource not found: sid-1")

    first.prompt = gone
    assert chat.send() == [("go", "plan")] and chat.child() is not first


@pytest.mark.parametrize("takes", ["no", "silent", "lies"])
def test_without_the_agents_own_word_nothing_goes_in(chat, takes):
    chat.sess.config("mode", "plan")
    chat.takes = takes
    chat.again()
    assert chat.value("mode") == "default", "the switch is not shown as on"
    assert chat.modes()[-1] == "default", "in today's chat neither"
    assert chat.send("do it", origin="operator") == []
    card = chat.cards()[-1]
    assert (card["code"], card["retryText"]) == ("mode_not_set", "do it") and card["detail"]
    assert chat.send("wake up", origin="nudge") == [] and "retryText" not in chat.cards()[-1]

    chat.child().takes = "yes"
    assert chat.send("again") == [("again", "plan")], "the next try sets it"


@pytest.mark.parametrize("takes", ["no", "silent", "lies"])
def test_a_switch_that_is_not_confirmed_is_not_on(chat, takes):
    chat.child().takes = takes
    assert chat.sess.config("mode", "plan")["ok"] is False
    assert chat.value("mode") == "default"
    assert chat.send() == [("go", "default")], "he was told, so his message goes in"


def test_an_agent_that_has_no_plan_mode_any_more(chat, monkeypatch):
    chat.sess.config("mode", "plan")
    with_mode = Omp.options
    monkeypatch.setattr(Omp, "options", staticmethod(lambda *a: with_mode(*a)[1:]))
    chat.again()
    assert chat.send(origin="operator") == [] and chat.cards()[-1]["code"] == "mode_not_set"


def test_a_word_that_comes_by_itself_is_enough(chat):
    chat.sess.config("mode", "plan")
    chat.takes = "push"
    chat.again()
    assert chat.send() == [("go", "plan")] and chat.cards() == []


def test_only_the_operator_lets_it_go(chat):
    """Also when the agent answers nothing at all: that way is always open."""
    chat.sess.config("mode", "plan")
    chat.takes = "no"
    chat.again()
    assert chat.send("one") == []
    chat.sess.config("mode", "default")
    assert chat.send("two") == [("two", "default")]
    chat.again()
    assert chat.send("three") == [("three", "default")]


def test_the_switch_opens_a_child_that_died(chat):
    chat.child().dies()
    assert chat.sess.config("mode", "plan")["ok"] and len(chat.children) == 2
    assert chat.send() == [("go", "plan")] and chat.cards() == []


def test_the_agent_leaves_plan_mode_when_a_plan_is_approved(chat):
    chat.sess.config("mode", "plan")
    chat.send("plan it")
    chat.child().says("default")
    chat.child().dies()
    assert chat.send("next") == [("next", "default")]


def test_what_a_session_says_while_it_is_opened_is_no_choice(chat):
    """omp pushes `default` when it loads a session."""
    chat.sess.config("mode", "plan")
    real = Omp.load_session

    def load(self, *a, **kw):
        out = real(self, *a, **kw)
        self.says("default")
        return out

    Omp.load_session = load
    try:
        chat.child().dies()
        assert chat.send() == [("go", "plan")]
    finally:
        Omp.load_session = real


def test_a_mode_the_operator_typed_as_a_command_holds_too(chat):
    chat.send("hello")
    chat.child().says("plan")  # `/plan`: omp takes it as a text
    chat.child().dies()
    assert chat.send() == [("go", "plan")]


def test_a_new_conversation_takes_it_along(chat):
    chat.sess.config("mode", "plan")
    child, real = chat.child(), chat.child().new_session

    def forgets(*a, **kw):
        child.now["mode"] = "default"
        return real(*a, **kw)

    child.new_session = forgets
    child._new_ids = ["sid-2"]
    chat.sess.new_session()
    assert chat.sess.wait_idle(5)
    assert chat.value("mode") == "plan" and chat.sess.state()["sessionId"] == "sid-2"
    assert chat.send() == [("go", "plan")]


def test_the_first_start_after_an_update_takes_what_the_old_daemon_showed(chat):
    chat.sess.config("mode", "plan")
    chat.sess.close()
    kept = json.loads(chat.file.read_text())
    assert kept.pop("choices")["mode"] == "plan"
    chat.file.write_text(json.dumps(kept))
    chat.start()
    assert chat.send() == [("go", "plan")]


def test_a_picked_model_holds_until_the_agent_gets_another_one(chat):
    assert chat.sess.pick_model("mc/b")["ok"]
    chat.again()
    assert chat.value("model") == "mc/b"
    chat.selector[0] = "mc/a2"
    chat.again()
    assert chat.value("model") != "mc/b", "the runtime was switched: the chat follows, as ever"


def test_a_thinking_level_holds_too(chat):
    chat.sess.config("thinking", "low")
    chat.again()
    assert chat.value("thinking") == "low"


def test_a_chat_that_made_room_for_another(tmp_path, monkeypatch):
    """Two chats, one place: each comes back in its own mode."""
    monkeypatch.setattr(acp_chat, "MODE_WORD_S", 0.05)
    ids = iter(["sid-a", "sid-b", "sid-c", "sid-d"])
    made = []

    def client(**kw):
        made.append(Omp(next(ids)))
        return made[-1]

    h = Harness(tmp_path, FakeMc(), max_open=1, client_class=client)
    try:
        said = h.send({"op": "config", "chatId": A, "id": "mode", "value": "plan"})
        assert said["ok"], said
        h.chat(A)
        for chat_id, text in ((B, "b"), (A, "a"), (B, "b2")):
            said = h.send({"op": "prompt", "chatId": chat_id, "text": text})
            assert said["ok"], said
            assert h.chat(chat_id).wait_idle(5)
        assert [x for c in made for x in c.ran_in] == [("b", "default"), ("a", "plan"), ("b2", "default")]
    finally:
        h.close()


def test_two_at_once_open_one_child(chat):
    """The operator taps the switch at the moment his message arrives."""
    chat.child().dies()
    chat.slow = 0.2
    tap = threading.Thread(target=chat.sess.config, args=("mode", "plan"))
    tap.start()
    time.sleep(0.05)
    chat.send()
    tap.join(5)
    assert len(chat.children) == 2


@pytest.mark.parametrize("takes, ran, status", [("yes", "plan", "done"), ("no", None, "failed")])
def test_a_switch_of_the_model_with_a_handover(tmp_path, monkeypatch, takes, ran, status):
    """Its first turn goes to a new session: in plan mode, or not at all."""
    import test_acp_chat_switch as sw

    monkeypatch.setattr(acp_chat, "MODE_WORD_S", 0.05)
    mc, old, new, back = sw.FakeMc(), Omp("sid-old"), Omp("sid-new"), Omp("sid-old")
    new.takes = takes
    p = sw.Pool(tmp_path, mc, [old, new, back])
    try:
        chat = sw._open(p)
        assert chat.wait_idle(5) and chat.config("mode", "plan")["ok"]
        assert p.send({"op": "switch", "chatId": sw.A, "switchEventId": sw.EV1, "action": "start", "package": "PKG"})["ok"]
        sw._wait_for(lambda: mc.reports)
        assert chat.wait_idle(5)
        assert mc.reports[0][2]["status"] == status
        assert [mode for _, mode in new.ran_in] == ([ran] if ran else [])
        if status == "failed":
            chat.prompt("on the old one")
            assert chat.wait_idle(5) and back.ran_in == [("on the old one", "plan")]
    finally:
        p.close()


def test_a_disk_that_takes_nothing_means_that_it_is_not_on(chat, monkeypatch):
    """Kept only in memory it would be gone with the next start, silently."""
    real = acp_chat.os.replace

    def full(a, b):
        if str(b).endswith("acp-chat.json"):
            raise OSError(28, "No space left on device")
        return real(a, b)

    with monkeypatch.context() as m:
        m.setattr(acp_chat.os, "replace", full)
        said = chat.sess.config("mode", "plan")
        assert (said["ok"], said["error"]) == (False, "mode_not_set") and "disk" in said["detail"]
        assert chat.value("mode") == "default" and chat.child().now["mode"] == "default"
        chat.child().dies()
        assert chat.send("now") == [("now", "default")]
    chat.again()
    assert chat.send() == [("go", "default")]


@pytest.mark.parametrize("wait", [0, 0.05, 0.15, 0.3])
def test_a_tap_and_a_message_on_a_dead_child(chat, wait):
    """The message comes while the switch is just opening it."""
    chat.child().dies()
    chat.slow = 0.2
    tap = threading.Thread(target=chat.sess.config, args=("mode", "plan"))
    tap.start()
    time.sleep(wait)
    chat.sess.prompt("go", origin="operator")
    assert chat.sess.wait_idle(5)
    tap.join(5)
    assert chat.cards() == [] and len([x for c in chat.children for x in c.ran_in]) == 1 and len(chat.children) == 2


def test_the_way_out_when_the_agent_offers_no_mode(chat, monkeypatch):
    chat.sess.config("mode", "plan")
    with_mode = Omp.options
    monkeypatch.setattr(Omp, "options", staticmethod(lambda *a: with_mode(*a)[1:]))
    chat.takes = "no"
    chat.again()
    assert chat.send("one") == []
    before = len(chat.cards())
    assert chat.sess.config("mode", "default")["ok"] and len(chat.cards()) == before
    assert len(chat.send("two")) == 1


def test_a_pick_that_did_not_fit_once_never_comes_back(chat):
    chat.sess.pick_model("mc/b")
    for selector in ("mc/other", "mc/a"):
        chat.selector[0] = selector
        chat.again()
    assert chat.value("model") != "mc/b" and "model" not in json.loads(chat.file.read_text())["choices"]


def test_a_level_the_model_does_not_know_is_no_error_card(chat, monkeypatch):
    chat.sess.config("thinking", "low")
    with_low = Omp.options

    def without(mode, thinking, model="mc/a"):
        rows = with_low(mode, thinking, model)
        rows[-1]["options"] = [{"value": "high", "name": "high"}]
        return rows

    monkeypatch.setattr(Omp, "options", staticmethod(without))
    chat.again()
    chat.again()
    assert chat.cards() == [] and not [c for c in chat.child().calls if c[0] == "set_config_option" and c[2] == "thinking"]


def test_a_level_the_agent_refuses_is_asked_for_once(chat, monkeypatch):
    chat.sess.config("thinking", "low")
    real = Omp.set_config_option

    def refuses(self, sid, key, value, timeout=30.0):
        if key == "thinking":
            self.calls.append(("set_config_option", sid, key, value))
            raise acp_client.ACPError("invalid value")
        return real(self, sid, key, value, timeout)

    monkeypatch.setattr(Omp, "set_config_option", refuses)
    chat.again()
    chat.again()
    assert chat.cards() == [] and not [c for c in chat.child().calls if c[2:3] == ("thinking",)]


def test_a_chat_without_plan_mode_waits_for_nothing(chat, monkeypatch):
    monkeypatch.setattr(acp_chat, "MODE_WORD_S", 5)
    chat.sess.config("mode", "plan")
    chat.sess.config("mode", "default")
    chat.takes = "silent"
    began = time.monotonic()
    chat.again()
    assert chat.send() and chat.send() and time.monotonic() - began < 2
    assert len([c for c in chat.child().calls if c[2:3] == ("mode",)]) == 1


@pytest.mark.parametrize("wait", [0.05, 0.3])
def test_plan_tapped_first_holds_for_the_message_behind_it(chat, wait):
    chat.child().dies()
    chat.slow = 0.4
    said = []
    tap = threading.Thread(target=lambda: said.append(chat.sess.config("mode", "plan")))
    tap.start()
    time.sleep(wait)
    assert chat.send("go", origin="operator") == [("go", "plan")]
    tap.join(5)
    assert said[0]["ok"], said


def test_plan_tapped_first_and_it_cannot_be_set(chat):
    """The switch says no, and the message behind it stays out."""
    chat.child().dies()
    chat.slow, chat.takes = 0.3, "no"
    said = []
    tap = threading.Thread(target=lambda: said.append(chat.sess.config("mode", "plan")))
    tap.start()
    time.sleep(0.1)
    assert chat.send("go", origin="operator") == []
    tap.join(5)
    assert not said[0]["ok"] and chat.cards()[-1]["code"] == "mode_not_set"


def test_a_tap_while_a_turn_runs_is_refused_and_not_remembered(chat):
    gate = threading.Event()
    chat.child().turns = [{"chunks": ["x"], "gate": gate}]
    chat.sess.prompt("long")
    assert chat.sess.config("mode", "plan") == {"ok": False, "error": "busy"}
    gate.set()
    assert chat.sess.wait_idle(5)
    assert chat.send() == [("go", "default")]


@pytest.mark.parametrize("opened_by", ["the switch", "the message"])
def test_stop_holds_up_a_message_that_waits_for_the_opening(chat, opened_by):
    chat.child().dies()
    chat.slow = 0.4
    tap = threading.Thread(target=chat.sess.config, args=("thinking", "low"))
    if opened_by == "the switch":
        tap.start()
        time.sleep(0.1)
    chat.sess.prompt("go", message_id="m-1")
    time.sleep(0.1)
    began = time.monotonic()
    chat.sess.cancel()
    assert time.monotonic() - began < 0.3 and chat.sess.wait_idle(5)
    if opened_by == "the switch":
        tap.join(5)
    assert [x for c in chat.children for x in c.ran_in] == []
    assert chat.send("next")[0][0] == "next", "and the chat goes on"


def test_a_refused_switch_holds_only_for_the_message_behind_it(chat):
    """The switch says no and shows it, so what is sent later goes in."""
    chat.child().dies()
    chat.slow, chat.takes = 0.3, "no"
    said = []
    tap = threading.Thread(target=lambda: said.append(chat.sess.config("mode", "plan")))
    tap.start()
    time.sleep(0.1)
    assert chat.send("one", origin="operator") == []
    tap.join(5)
    assert not said[0]["ok"] and chat.value("mode") == "default"
    assert chat.send("later") == [("later", "default")]
    chat.again()
    assert chat.send("anew") == [("anew", "default")]


@pytest.mark.parametrize("takes", ["no", "yes"])
def test_two_devices_switch_it_on(chat, takes):
    chat.child().dies()
    chat.slow, chat.takes = 0.2, takes
    said = []
    taps = [threading.Thread(target=lambda: said.append(chat.sess.config("mode", "plan"))) for _ in range(2)]
    for t in taps:
        t.start()
        time.sleep(0.05)
    for t in taps:
        t.join(5)
    assert [x["ok"] for x in said] == [takes == "yes"] * 2
    assert chat.send() == [("go", "plan" if takes == "yes" else "default")]


def test_two_devices_and_a_message_behind_them(chat):
    chat.child().dies()
    chat.slow, chat.takes = 0.3, "no"
    taps = [threading.Thread(target=chat.sess.config, args=("mode", "plan")) for _ in range(2)]
    for t in taps:
        t.start()
        time.sleep(0.05)
    assert chat.send("one") == []
    for t in taps:
        t.join(5)
    assert chat.send("later") == [("later", "default")], "both were told that it is not on"


def test_off_while_on_is_still_being_opened(chat):
    chat.child().dies()
    chat.slow = 0.3
    said = []
    tap = threading.Thread(target=lambda: said.append(chat.sess.config("mode", "plan")))
    tap.start()
    time.sleep(0.1)
    assert chat.sess.config("mode", "default")["ok"]
    tap.join(5)
    assert said[0]["ok"] is False, "it is not on"
    assert chat.send() == [("go", "default")] and chat.value("mode") == "default"
