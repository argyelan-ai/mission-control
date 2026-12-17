#!/usr/bin/env python3
"""A chat that is open across a runtime switch follows the runtime's model.

Live 16.12.2026: a further omp chat was loaded on 13.12. (omp child started
then), the runtime switched GLM -> DeepSeek on 15.12. MC re-rendered
models.yml + omp.env, but the chat's omp child never re-pinned: the pin ran
only on session/new and session/load, and the open session needed neither.
Every turn up to the 16th asked for the old model by name.

Two omp 18.14.2 facts these tests pin (checked against the real binary in a
throwaway container, see the PR):

* a running child refuses a model its registry does not know yet
  (``Unknown ACP model``) — the offered list of the open session is the
  snapshot of the child's start;
* a FRESH child refuses ``session/load`` of a session whose last model is
  not in its registry (``Could not restore model``) — with or without
  ``--model <selector>``. #1174 claimed ``--model`` rescues the load; the
  real binary says no (17.12.2026, test_acp_chat_restores_gone_model.py).
  What makes the load work is the old id in models.yml: render-omp-config.sh
  writes former models as aliases, the daemon heals the rest.

So: at the start of a turn the daemon re-reads the selector. Offered ->
re-pin in place. Not offered -> a fresh child (launched with ``--model``,
models.yml re-rendered with the old id as an alias) loads the same session
and is swapped in; the old one goes only after the new one loaded. An
explicit model pin (resolver None) is never touched.
Model names here are neutral.

  pytest docker/omp-bridge/tests/test_acp_chat_follows_runtime_model.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_client  # noqa: E402
import acp_model  # noqa: E402
from test_acp_chat import entries_of_type, read_lines  # noqa: E402
from test_acp_model_freshness import StrictClient, model_pins, session_result  # noqa: E402

import acp_chat  # noqa: E402

OLD = "mc-openai/Old-Model-1"
NEW = "mc-openai/New-Model-2"


class Child(StrictClient):
    """One omp child: a launch command like ACPClient's, and omp's load rule
    (a session whose model is not in the child's registry does not load —
    ``--model`` does not change that, omp 18.14.2)."""

    def __init__(self, *, offered, session_model=OLD, refuse_load=False, **kw):
        super().__init__(session_result=session_result(*offered, current=session_model), **kw)
        self._command = ["omp", "acp", "--hook", "/opt/omp-bridge/guard-hook.mjs"]
        self._offered = list(offered)
        self._session_model = session_model
        self._refuse_load = refuse_load

    def load_session(self, session_id, cwd, mcp_servers=None, timeout=60.0):
        self.calls.append(("load_session", session_id, cwd))
        if self._refuse_load or self._session_model not in self._offered:
            raise acp_client.ACPError(
                f"session/load failed: Internal error (Could not restore model {self._session_model})")
        self.last_session_result = dict(self._session_result)
        return self.last_session_result

    def close(self):
        self.calls.append(("close",))
        self.closed = True


class Factory:
    """Hands out the scripted children in order, records them."""

    def __init__(self, *children):
        self._queue = list(children)
        self.made: list[Child] = []
        self.asked = 0  # every call, also the ones with no child left

    def __call__(self):
        self.asked += 1
        child = self._queue.pop(0)
        self.made.append(child)
        return child


class Selector:
    """What omp.env says right now (acp_model.current_selector in production)."""

    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


def make(tmp: Path, factory, resolver, **kw) -> acp_chat.ChatSession:
    state_dir, sessions_dir = tmp / "state", tmp / "sessions"
    state_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return acp_chat.ChatSession(
        client_factory=factory, cwd=str(tmp / "work"), state_dir=state_dir,
        sessions_dir=sessions_dir, driver="omp", model=OLD, model_resolver=resolver, **kw,
    )


def turn(sess, text="hello"):
    assert sess.prompt(text)["ok"]
    assert sess.wait_idle(timeout=5)


def prompts(child) -> list[str]:
    return [c[2] for c in child.calls if c[0] == "prompt"]


def test_the_model_flag_does_not_rescue_a_load_omp_18_14_2():
    """The fact #1174 had wrong, pinned in the fake every test here uses:
    a child launched with ``--model`` still refuses a session whose model is
    not in its registry (real binary: scripts/tests/omp_model_restore/)."""
    child = Child(offered=[NEW], session_model=OLD)
    child._command = acp_model.launch_command(child._command, NEW)
    try:
        child.load_session("sid-1", "/w")
    except acp_client.ACPError as exc:
        assert f"Could not restore model {OLD}" in str(exc)
    else:
        raise AssertionError("the fake loaded a session whose model is gone")


def test_launch_command_adds_or_replaces_the_model_flag():
    base = ["omp", "acp", "--hook", "h.mjs"]
    assert acp_model.launch_command(base, NEW) == base + ["--model", NEW]
    assert acp_model.launch_command(base + ["--model", OLD], NEW) == base + ["--model", NEW]
    assert acp_model.launch_command(base, None) == base
    assert base == ["omp", "acp", "--hook", "h.mjs"], "the caller's list is never changed"


def test_every_child_is_launched_on_the_model_it_will_run(tmp_path):
    """Start of the daemon: the child gets ``--model`` = the selector (a
    fresh session opens on it; it does NOT rescue a load, see the module
    docstring)."""
    selector = Selector(NEW)
    first = Child(offered=[NEW], session_model=NEW, turns=[{"chunks": ["hi"]}])
    sess = make(tmp_path, Factory(first), selector)
    sess.start()
    try:
        assert first._command[-2:] == ["--model", NEW]
        assert model_pins(first) == [NEW]
    finally:
        sess.close()


def test_open_session_follows_a_runtime_switch_when_the_child_offers_the_model(tmp_path):
    selector = Selector(OLD)
    child = Child(offered=[OLD, NEW], turns=[{"chunks": ["a"]}, {"chunks": ["b"]}])
    sess = make(tmp_path, Factory(child), selector)
    sess.start()
    try:
        turn(sess)
        assert model_pins(child) == [OLD]
        selector.value = NEW  # the runtime switch re-rendered omp.env
        turn(sess)
        pins = [i for i, c in enumerate(child.calls) if c[0] == "set_config_option" and c[3] == NEW]
        second_prompt = [i for i, c in enumerate(child.calls) if c[0] == "prompt"][1]
        assert pins and pins[0] < second_prompt, "the turn must already run on the new model"
        assert model_pins(child) == [OLD, NEW]
    finally:
        sess.close()


def test_open_session_moves_to_a_fresh_child_when_the_old_one_does_not_know_the_model(tmp_path):
    """The live case: the child of the 13th offers only the old model. The
    re-render made the old id an alias (registry of the fresh child: both;
    the alias list beside models.yml names the old one, so it is not
    offered)."""
    selector = Selector(OLD)
    old_child = Child(offered=[OLD], session_model=OLD, turns=[{"chunks": ["a"]}])
    new_child = Child(offered=[NEW, OLD], session_model=OLD, turns=[{"chunks": ["b"]}])
    factory = Factory(old_child, new_child)
    models_dir = tmp_path / "agent"
    models_dir.mkdir()
    sess = make(tmp_path, factory, selector, models_dir=models_dir)
    sess.start()
    try:
        turn(sess)
        selector.value = NEW
        (models_dir / "model-aliases").write_text("Old-Model-1\n")  # the render
        turn(sess, "after the switch")
        assert len(factory.made) == 2
        assert new_child._command[-2:] == ["--model", NEW]
        assert ("load_session", "sid-1", str(tmp_path / "work")) in new_child.calls
        assert model_pins(new_child) == [NEW]
        assert prompts(new_child) == ["after the switch"] and prompts(old_child) == ["hello"]
        assert old_child.closed and not new_child.closed
        lines = read_lines(sess.transcript_path)
        assert not entries_of_type(lines, "custom_message", "chat_error")
        notices = [n["data"] for n in entries_of_type(lines, "custom_message", "chat_notice")]
        assert {"code": "model_fallback", "previous": "Old-Model-1", "current": "New-Model-2"} in notices
        # Same conversation: no new session, no reset card.
        assert not any(c[0] == "new_session" for c in new_child.calls)
        assert sess.state()["sessionId"] == "sid-1"
    finally:
        sess.close()


def test_a_fresh_child_that_cannot_load_leaves_the_old_one_running(tmp_path):
    """Never trade a working chat for a broken one: the old child stays, the
    turn runs, and the move is not retried on every turn."""
    selector = Selector(OLD)
    old_child = Child(offered=[OLD], turns=[{"chunks": ["a"]}, {"chunks": ["b"]}, {"chunks": ["c"]}])
    bad_child = Child(offered=[NEW], refuse_load=True)
    factory = Factory(old_child, bad_child)
    sess = make(tmp_path, factory, selector)
    sess.start()
    try:
        turn(sess)
        selector.value = NEW
        turn(sess, "second")
        turn(sess, "third")
        assert factory.asked == 2, "one attempt per runtime switch, not one per turn"
        assert bad_child.closed and not old_child.closed
        assert prompts(old_child) == ["hello", "second", "third"]
    finally:
        sess.close()


def test_an_explicit_model_pin_is_not_followed(tmp_path):
    """resolver None = MC pinned this chat to a model (chat switch): a
    runtime switch does not move it."""
    child = Child(offered=[OLD, NEW], turns=[{"chunks": ["a"]}, {"chunks": ["b"]}])
    state_dir, sessions_dir = tmp_path / "state", tmp_path / "sessions"
    state_dir.mkdir(parents=True)
    sessions_dir.mkdir(parents=True)
    sess = acp_chat.ChatSession(client_factory=Factory(child), cwd=str(tmp_path / "work"),
                                state_dir=state_dir, sessions_dir=sessions_dir, driver="omp",
                                model=OLD, model_resolver=None)
    sess.start()
    try:
        turn(sess)
        turn(sess)
        assert model_pins(child) == [OLD]
    finally:
        sess.close()


def test_same_selector_costs_nothing_per_turn(tmp_path):
    selector = Selector(OLD)
    child = Child(offered=[OLD], turns=[{"chunks": ["a"]}, {"chunks": ["b"]}])
    factory = Factory(child)
    sess = make(tmp_path, factory, selector)
    sess.start()
    try:
        turn(sess)
        turn(sess)
        assert model_pins(child) == [OLD] and len(factory.made) == 1
    finally:
        sess.close()


def test_a_host_harness_child_gets_no_omp_flag(tmp_path):
    """``--model`` is omp's flag; Hermes (driver hermes) keeps its command."""
    child = Child(offered=[OLD], turns=[{"chunks": ["a"]}])
    state_dir, sessions_dir = tmp_path / "state", tmp_path / "sessions"
    state_dir.mkdir(parents=True)
    sessions_dir.mkdir(parents=True)
    sess = acp_chat.ChatSession(client_factory=Factory(child), cwd=str(tmp_path / "work"),
                                state_dir=state_dir, sessions_dir=sessions_dir, driver="hermes",
                                model=OLD, model_resolver=Selector(OLD))
    sess.start()
    try:
        assert "--model" not in child._command
    finally:
        sess.close()


def test_a_model_picked_over_the_socket_is_not_moved_by_a_runtime_switch(tmp_path):
    """MC's model-only switch (and the composer's model chip) reach the
    daemon as the socket `config` op: that pick is an explicit pin. Found by
    the fresh review: before, the next runtime switch re-pinned the chat to
    the runtime's model while MC kept showing the pick."""
    selector = Selector(OLD)
    child = Child(offered=[OLD, NEW, "mc-openai/Picked-3"],
                  turns=[{"chunks": ["a"]}, {"chunks": ["b"]}])
    sess = make(tmp_path, Factory(child), selector)
    sess.start()
    try:
        assert acp_chat.dispatch(sess, {"op": "config", "id": "model",
                                              "value": "mc-openai/Picked-3"})["ok"]
        turn(sess)
        selector.value = NEW
        turn(sess)
        assert model_pins(child) == [OLD, "mc-openai/Picked-3"]
    finally:
        sess.close()


def test_a_refused_pick_keeps_following(tmp_path):
    selector = Selector(OLD)
    child = Child(offered=[OLD, NEW], turns=[{"chunks": ["a"]}])
    sess = make(tmp_path, Factory(child), selector)
    sess.start()
    try:
        answer = acp_chat.dispatch(sess, {"op": "config", "id": "model",
                                                "value": "mc-openai/Not-Offered"})
        assert not answer["ok"]
        selector.value = NEW
        turn(sess)
        assert model_pins(child)[-1] == NEW
    finally:
        sess.close()


if __name__ == "__main__":  # pragma: no cover
    import pytest

    raise SystemExit(pytest.main([__file__, "-v"]))
