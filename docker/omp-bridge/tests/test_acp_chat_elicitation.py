#!/usr/bin/env python3
"""Chat package P3 — question cards (ACP form elicitation) and plan mode.

The request shapes below are copied from omp 18.10.1's ACP agent
(`elicitFromAcpClient` / `askDialog` / `#requestAcpPlanApprovalChoice`):
omp only asks when the client advertises `clientCapabilities.elicitation.form`,
then sends `elicitation/create` and waits for `{action, content}`.

Three layers:
  * ACPClient — capability advertised only with a handler; the request is
    held (not answered on the reader thread) and answered via respond().
  * ChatSession — card line in the transcript, `answer` op, expiry when the
    turn ends or the daemon restarts, plan-mode state.
  * the task path never opts in (bridge.py builds no elicitation handler).
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402
import acp_chat_events  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import (  # noqa: E402
    SESSION_RESULT,
    FakeClient,
    entries_of_type,
    make_session,
    read_lines,
)

# ── omp's request shapes ─────────────────────────────────────────────────────

SELECT_PARAMS = {
    "mode": "form",
    "sessionId": "sid-1",
    "message": "Which database?",
    "requestedSchema": {
        "type": "object",
        "properties": {"value": {"type": "string", "enum": ["Postgres", "SQLite"]}},
        "required": ["value"],
    },
}

CONFIRM_PARAMS = {
    "mode": "form",
    "sessionId": "sid-1",
    "message": "Delete the branch?\n\nIt has no PR.",
    "requestedSchema": {
        "type": "object",
        "properties": {"value": {"type": "boolean"}},
        "required": ["value"],
    },
}

ASK_PARAMS = {
    "mode": "form",
    "sessionId": "sid-1",
    "message": "Answer 2 questions",
    "requestedSchema": {
        "type": "object",
        "properties": {
            "q0": {"type": "string", "title": "Which framework?", "description": "Frontend",
                   "oneOf": [{"const": "React", "title": "React", "description": "the usual"},
                             {"const": "Vue", "title": "Vue"}],
                   "default": "React"},
            "q0__other": {"type": "string", "title": "Other (type your own)"},
            "q1": {"type": "array", "title": "Which checks?",
                   "items": {"anyOf": [{"const": "lint", "title": "lint"},
                                       {"const": "test", "title": "test"}]}},
            "q1__other": {"type": "string", "title": "Other (type your own)"},
        },
    },
}

PLAN_PARAMS = {
    "mode": "form",
    "sessionId": "sid-1",
    "message": 'Approve plan "Add login" and start implementation?\n\n# Plan\n1. form',
    "requestedSchema": {
        "type": "object",
        "properties": {"value": {"type": "string",
                                 "enum": ["Approve and execute", "Refine plan"]}},
        "required": ["value"],
    },
}


class ElicitingClient(FakeClient):
    """FakeClient plus the elicitation surface of ACPClient."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._elicit = None
        self.replies: list[tuple] = []

    def on_elicitation(self, cb, on_complete=None):
        self._elicit = cb

    def respond(self, request_id, result):
        self.replies.append((request_id, result))

    def set_config_option(self, session_id, key, value, timeout=30.0):
        """omp answers with the whole set as it is then; for the mode the
        daemon goes by that word."""
        said = super().set_config_option(session_id, key, value, timeout)
        if key != "mode":
            return said
        options = json.loads(json.dumps(self._session_result["configOptions"]))
        next(o for o in options if o["id"] == "mode")["currentValue"] = value
        return {"configOptions": options}

    def ask(self, rpc_id, params):
        assert self._elicit is not None, "chat daemon registered no elicitation handler"
        self._elicit(rpc_id, params)


def _cards(lines):
    return entries_of_type(lines, "custom_message", acp_chat_events.ELICITATION_CUSTOM_TYPE)


def _results(lines):
    return [l["data"] for l in
            entries_of_type(lines, "custom", acp_chat_events.ELICITATION_RESULT_CUSTOM_TYPE)]


def _started(tmp_path, **kw):
    client = ElicitingClient(session_result=SESSION_RESULT, **kw)
    sess = make_session(tmp_path, client, elicitation=True)
    sess.start()
    return client, sess


def _wait_busy(sess):
    deadline = time.time() + 3
    while not sess.state()["busy"] and time.time() < deadline:
        time.sleep(0.01)


# ── ACPClient ────────────────────────────────────────────────────────────────


class _WireClient(acp_client.ACPClient):
    """ACPClient with the pipe replaced by a list — no process."""

    def __init__(self):
        super().__init__()
        self.sent: list[dict] = []

    def _send_raw(self, obj):
        self.sent.append(obj)

    def _request(self, method, params, timeout=300.0):
        self.sent.append({"method": method, "params": params})
        return {}


def test_capability_is_advertised_only_with_a_handler():
    plain = _WireClient()
    plain.initialize()
    caps = plain.sent[-1]["params"]["clientCapabilities"]
    assert "elicitation" not in caps, "task runs must not advertise elicitation"

    asking = _WireClient()
    asking.on_elicitation(lambda rid, params: None)
    asking.initialize()
    caps = asking.sent[-1]["params"]["clientCapabilities"]
    assert caps["elicitation"] == {"form": {}}
    assert caps["fs"] == {"readTextFile": True, "writeTextFile": True}


def test_request_is_held_then_answered_with_the_same_id():
    client = _WireClient()
    seen = []
    client.on_elicitation(lambda rid, params: seen.append((rid, params)))
    client._dispatch({"jsonrpc": "2.0", "id": 7, "method": "elicitation/create",
                      "params": SELECT_PARAMS})
    assert seen == [(7, SELECT_PARAMS)]
    assert client.sent == [], "the reader thread must not answer for the operator"
    client.respond(7, {"action": "accept", "content": {"value": "SQLite"}})
    assert client.sent == [{"jsonrpc": "2.0", "id": 7,
                            "result": {"action": "accept", "content": {"value": "SQLite"}}}]


def test_without_handler_the_request_is_refused_as_before():
    client = _WireClient()
    client._dispatch({"jsonrpc": "2.0", "id": 8, "method": "elicitation/create",
                      "params": SELECT_PARAMS})
    assert client.sent[0]["error"]["code"] == -32601


def test_broken_handler_declines_instead_of_hanging_omp():
    client = _WireClient()

    def boom(rid, params):
        raise RuntimeError("bug")

    client.on_elicitation(boom)
    client._dispatch({"jsonrpc": "2.0", "id": 9, "method": "elicitation/create",
                      "params": SELECT_PARAMS})
    assert client.sent == [{"jsonrpc": "2.0", "id": 9, "result": {"action": "decline"}}]


# ── ChatSession: the card ────────────────────────────────────────────────────


def test_question_becomes_a_card_and_an_accepted_answer_reaches_omp(tmp_path):
    gate = threading.Event()
    client, sess = _started(tmp_path, turns=[{"gate": gate}])
    sess.prompt("pick a db")
    _wait_busy(sess)
    client.ask(41, SELECT_PARAMS)

    cards = _cards(read_lines(sess.transcript_path))
    assert len(cards) == 1
    data = cards[0]["data"]
    assert data["message"] == "Which database?"
    assert data["schema"]["properties"]["value"]["enum"] == ["Postgres", "SQLite"]
    assert cards[0]["content"] == "Which database?"
    eid = data["elicitationId"]
    assert [e["id"] for e in sess.state()["elicitations"]] == [eid]

    assert acp_chat.dispatch(sess, {"op": "answer", "id": eid, "action": "accept",
                                    "content": {"value": "SQLite"}}) == \
        {"ok": True, "status": "answered"}
    assert client.replies == [(41, {"action": "accept", "content": {"value": "SQLite"}})]
    assert sess.state()["elicitations"] == []
    assert _results(read_lines(sess.transcript_path)) == [
        {"elicitationId": eid, "status": "answered", "content": {"value": "SQLite"}}
    ]

    # a second click (other tab, double tap) is a clear refusal
    again = sess.answer(eid, "accept", {"value": "SQLite"})
    assert again == {"ok": False, "error": "not_pending"}
    assert len(client.replies) == 1

    gate.set()
    assert sess.wait_idle(timeout=5)
    sess.close()


def test_cancel_and_decline_send_no_content(tmp_path):
    gate = threading.Event()
    client, sess = _started(tmp_path, turns=[{"gate": gate}])
    sess.prompt("x")
    _wait_busy(sess)
    client.ask(1, CONFIRM_PARAMS)
    client.ask(2, PLAN_PARAMS)
    first, second = [c["data"]["elicitationId"] for c in _cards(read_lines(sess.transcript_path))]
    assert sess.answer(first, "cancel")["status"] == "cancelled"
    assert sess.answer(second, "decline")["status"] == "declined"
    assert client.replies == [(1, {"action": "cancel"}), (2, {"action": "decline"})]
    statuses = [r["status"] for r in _results(read_lines(sess.transcript_path))]
    assert statuses == ["cancelled", "declined"]
    gate.set()
    sess.wait_idle(timeout=5)
    sess.close()


def test_invalid_answers_are_refused_and_the_card_stays_open(tmp_path):
    gate = threading.Event()
    client, sess = _started(tmp_path, turns=[{"gate": gate}])
    sess.prompt("x")
    _wait_busy(sess)
    client.ask(1, SELECT_PARAMS)
    client.ask(2, CONFIRM_PARAMS)
    client.ask(3, ASK_PARAMS)
    sel, conf, ask = [c["data"]["elicitationId"] for c in _cards(read_lines(sess.transcript_path))]

    assert sess.answer(sel, "accept", {"value": "MySQL"})["error"] == "bad_content"
    assert sess.answer(sel, "accept", {})["error"] == "bad_content"  # required
    assert sess.answer(conf, "accept", {"value": "yes"})["error"] == "bad_content"
    assert sess.answer(ask, "accept", {"q9": "x"})["error"] == "bad_content"
    assert sess.answer(ask, "accept", {"q1": ["deploy"]})["error"] == "bad_content"
    assert sess.answer(sel, "maybe")["error"] == "bad_action"
    assert client.replies == []
    assert len(sess.state()["elicitations"]) == 3

    # the askDialog shape: a choice, a free-text "other", a multi-select
    ok = sess.answer(ask, "accept", {"q0": "Vue", "q1": ["lint", "test"],
                                     "q1__other": "e2e"})
    assert ok["ok"] is True
    assert client.replies[-1] == (3, {"action": "accept", "content": {
        "q0": "Vue", "q1": ["lint", "test"], "q1__other": "e2e"}})
    assert sess.answer(conf, "accept", {"value": False})["ok"] is True
    gate.set()
    sess.wait_idle(timeout=5)
    sess.close()


def test_ask_schema_survives_cleaning_with_default_and_other(tmp_path):
    schema = acp_chat.clean_schema(ASK_PARAMS["requestedSchema"])
    q0 = schema["properties"]["q0"]
    assert q0["default"] == "React"
    assert q0["oneOf"][0] == {"const": "React", "title": "React", "description": "the usual"}
    assert schema["properties"]["q0__other"] == {"type": "string",
                                                 "title": "Other (type your own)"}
    assert [c["const"] for c in schema["properties"]["q1"]["items"]["anyOf"]] == ["lint", "test"]
    # unknown fields never reach the transcript
    dirty = {"type": "object", "properties": {"value": {"type": "string", "x-secret": "s",
                                                        "enum": ["a"]}}}
    assert acp_chat.clean_schema(dirty)["properties"]["value"] == {"type": "string",
                                                                  "enum": ["a"]}
    assert acp_chat.clean_schema({"type": "object", "properties": {}}) is None


def test_url_mode_and_garbage_are_declined_at_once(tmp_path):
    client, sess = _started(tmp_path)
    client.ask(5, {"mode": "url", "sessionId": "sid-1", "message": "open",
                   "url": "https://example.invalid", "elicitationId": "e"})
    client.ask(6, {"mode": "form", "sessionId": "sid-1", "message": "?",
                   "requestedSchema": {"type": "object"}})
    assert client.replies == [(5, {"action": "decline"}), (6, {"action": "decline"})]
    assert _cards(read_lines(sess.transcript_path)) == []
    sess.close()


def test_open_card_expires_when_the_turn_ends(tmp_path):
    """omp's own timeout (form mode has no elicitation/complete) or Stop end
    the turn — the card must then say "no longer open"."""
    gate = threading.Event()
    client, sess = _started(tmp_path, turns=[{"gate": gate}])
    sess.prompt("x")
    _wait_busy(sess)
    client.ask(11, SELECT_PARAMS)
    eid = _cards(read_lines(sess.transcript_path))[0]["data"]["elicitationId"]
    gate.set()
    assert sess.wait_idle(timeout=5)
    assert _results(read_lines(sess.transcript_path)) == [
        {"elicitationId": eid, "status": "expired"}
    ]
    assert client.replies == [(11, {"action": "cancel"})]
    assert sess.state()["elicitations"] == []
    assert sess.answer(eid, "accept", {"value": "SQLite"}) == {"ok": False,
                                                              "error": "not_pending"}
    sess.close()


def test_restart_expires_what_the_previous_daemon_held(tmp_path):
    gate = threading.Event()
    client, sess = _started(tmp_path, turns=[{"gate": gate}])
    sess.prompt("x")
    _wait_busy(sess)
    client.ask(21, PLAN_PARAMS)
    eid = _cards(read_lines(sess.transcript_path))[0]["data"]["elicitationId"]
    # the daemon dies with the card open (state mirror still lists it)
    persisted = json.loads(sess.state_file.read_text())
    assert [e["id"] for e in persisted["elicitations"]] == [eid]
    sess._closed = True
    gate.set()
    sess.wait_idle(timeout=5)

    client2 = ElicitingClient(session_result=SESSION_RESULT)
    sess2 = make_session(tmp_path, client2, elicitation=True)
    sess2.start()
    assert {"elicitationId": eid, "status": "expired"} in _results(
        read_lines(sess2.transcript_path))
    assert sess2.answer(eid, "accept", {"value": "Refine plan"})["error"] == "not_pending"
    sess2.close()


def test_daemon_without_opt_in_never_asks(tmp_path):
    client = ElicitingClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client)  # default: elicitation off (host chat)
    sess.start()
    assert client._elicit is None
    sess.close()


def test_task_path_never_registers_an_elicitation_handler():
    """bridge.run_acp_once drives unattended task runs — a question there
    would stall the task forever. Source check: it never opts in."""
    source = (ROOT / "bridge.py").read_text(encoding="utf-8")
    assert "on_elicitation" not in source
    assert "elicitation=True" not in source


# ── plan mode ────────────────────────────────────────────────────────────────

MODE_RESULT = {
    **SESSION_RESULT,
    "configOptions": SESSION_RESULT["configOptions"] + [
        {"id": "mode", "name": "Mode", "category": "mode", "type": "select",
         "currentValue": "default",
         "options": [{"value": "default", "name": "Default"},
                     {"value": "plan", "name": "Plan"}]},
    ],
}


def _mode_of(state):
    return next(o["currentValue"] for o in state["configOptions"] if o["id"] == "mode")


def test_current_mode_update_moves_state_and_writes_a_quiet_line(tmp_path):
    client = ElicitingClient(session_result=MODE_RESULT)
    sess = make_session(tmp_path, client, elicitation=True)
    sess.start()
    assert sess.config("mode", "plan")["ok"] is True
    assert ("set_config_option", "sid-1", "mode", "plan") in client.calls
    client.fire({"sessionId": "sid-1",
                 "update": {"sessionUpdate": "current_mode_update", "currentModeId": "plan"}})
    assert _mode_of(sess.state()) == "plan"
    assert _mode_of(json.loads(sess.state_file.read_text())) == "plan"
    modes = entries_of_type(read_lines(sess.transcript_path), "custom",
                            acp_chat_events.MODE_CUSTOM_TYPE)
    assert [m["data"] for m in modes] == [{"modeId": "plan"}]

    # omp leaves plan mode on approval -> back to default
    client.fire({"sessionId": "sid-1",
                 "update": {"sessionUpdate": "current_mode_update", "currentModeId": "default"}})
    assert _mode_of(sess.state()) == "default"
    sess.close()


def test_session_info_update_is_mirrored_not_shown(tmp_path):
    client, sess = _started(tmp_path)
    client.fire({"sessionId": "sid-1",
                 "update": {"sessionUpdate": "session_info_update", "title": "Login form"}})
    assert sess.state()["sessionInfo"] == {"title": "Login form"}
    lines = read_lines(sess.transcript_path)
    assert not [l for l in lines if "Login form" in json.dumps(l)]
    sess.close()


@pytest.mark.parametrize("call_comes", [True, False])
def test_the_journal_waits_a_moment_for_the_call(tmp_path, monkeypatch, call_comes):
    import chat_journal
    monkeypatch.setattr(acp_chat.ChatSession, "QUESTION_WAITS_S", 0.2)
    client = ElicitingClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client, elicitation=True, journal=True)
    sess.start()
    try:
        client.ask(5, ASK_PARAMS)
        assert len(_cards(read_lines(sess.transcript_path))) == 1, "today's chat does not wait"
        path = next((tmp_path / "sessions" / ".mc" / "journal").glob("*.jsonl"))

        def opened():
            return [x for x in chat_journal.read_lines(path) if x["type"] == "request_opened"]

        assert opened() == []
        if call_comes:
            sess._journal.do("_call_has_come", "c1", {"questions": [
                {"question": "Which framework?", "options": [{"label": "React"}, {"label": "Vue"}]},
                {"question": "Which checks?", "multi": True, "options": [{"label": "lint"}, {"label": "test"}]}]})
            assert opened()[0]["data"]["call"] == "c1"
        time.sleep(0.5)
        assert len(opened()) == 1 and opened()[0]["data"].get("call") == ("c1" if call_comes else None)
    finally:
        sess.close()


# ── tool names (ACP sends only a coarse kind) ────────────────────────────────


def _tool_call(call_id, kind="other", title="Ask the operator"):
    return {"sessionId": "sid-1", "update": {
        "sessionUpdate": "tool_call", "toolCallId": call_id, "kind": kind,
        "title": title, "status": "pending",
        "rawInput": {"questions": [{"id": "drink", "question": "Tea?"}]}}}


def _tool_names(lines):
    out = []
    for line in entries_of_type(lines, "message"):
        for block in (line.get("message") or {}).get("content") or []:
            if block.get("type") == "toolCall":
                out.append(block["name"])
    return out


def test_tool_name_comes_from_omps_own_session_file(tmp_path):
    """Live 13.10.2026: the ask tool showed as "other: …" in the history.
    omp's own file of the session (same folder, same session id) has the
    real name; the chat daemon looks it up."""
    client, sess = _started(tmp_path)
    # omp's file sits in the session folder; MC's copy in its .mc/ (S1-R3).
    native = sess.transcript_path.parent.parent / "2026-10-13T10-02-56-297Z_sid-1.jsonl"
    native.write_text(json.dumps({"type": "message", "message": {"role": "assistant", "content": [
        {"type": "toolCall", "id": "call_ask1", "name": "ask", "arguments": {}}]}},
        separators=(",", ":")) + "\n")
    client.fire(_tool_call("call_ask1"))
    client.fire(_tool_call("call_gone"))          # not in omp's file -> kind stays
    client.fire(_tool_call("call_rd", kind="read", title="read x"))
    assert _tool_names(read_lines(sess.transcript_path)) == ["ask", "other", "read"]
    sess.close()


def test_omp_tool_name_reads_only_matching_ids(tmp_path):
    f = tmp_path / "omp.jsonl"
    f.write_text('{"type":"toolCall","id":"call_a","name":"ask"}\n'
                 '{"type": "toolCall", "id": "call_b", "name": "browser"}\n')
    assert acp_chat_events.omp_tool_name(f, "call_a") == "ask"
    assert acp_chat_events.omp_tool_name(f, "call_b") == "browser"
    assert acp_chat_events.omp_tool_name(f, "call_c") is None
    assert acp_chat_events.omp_tool_name(None, "call_a") is None


# ── round 3: plan approval cancel stops; no mode switch mid-question ────────


def test_plan_approval_is_recognised_in_one_place():
    schema = PLAN_PARAMS["requestedSchema"]
    assert acp_chat.is_plan_approval(PLAN_PARAMS["message"], schema) is True
    # same words with other choices: a later omp can ask like that
    three = {"type": "object", "properties": {"value": {
        "type": "string", "enum": ["a", "b", "c"]}}}
    assert acp_chat.is_plan_approval(PLAN_PARAMS["message"], three) is True
    # another message with one of the known choices
    assert acp_chat.is_plan_approval("Which database?", schema) is True
    assert acp_chat.is_plan_approval(SELECT_PARAMS["message"], SELECT_PARAMS["requestedSchema"]) is False


def test_todays_card_says_too_that_its_heading_only_counts(tmp_path):
    client = ElicitingClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client, elicitation=True)
    sess.start()
    client.ask(1, ASK_PARAMS)
    client.ask(2, SELECT_PARAMS)
    assert [c["data"].get("counted") for c in _cards(read_lines(sess.transcript_path))] == [True, None]
    sess.close()


def test_cancel_on_the_plan_card_stops_the_turn(tmp_path):
    """Live 13.10.2026: "Skip" = cancel = "keep planning" for omp, and the
    model proposed again 6 s later. On the plan card cancel also stops."""
    client, sess = _started(tmp_path, turns=[{"block": True, "stopReason": "cancelled"}])
    sess.prompt("plan it")
    _wait_busy(sess)
    client.ask(31, PLAN_PARAMS)
    card = _cards(read_lines(sess.transcript_path))[0]
    assert card["data"]["planApproval"] is True
    answer = sess.answer(card["data"]["elicitationId"], "cancel")
    assert answer == {"ok": True, "status": "cancelled", "stopped": True}
    assert client.replies == [(31, {"action": "cancel"})]
    assert any(c[0] == "cancel" for c in client.calls), "the turn must be stopped"
    assert sess.wait_idle(timeout=5)
    sess.close()


def test_cancel_on_an_ordinary_card_lets_the_agent_continue(tmp_path):
    gate = threading.Event()
    client, sess = _started(tmp_path, turns=[{"gate": gate}])
    sess.prompt("x")
    _wait_busy(sess)
    client.ask(32, SELECT_PARAMS)
    card = _cards(read_lines(sess.transcript_path))[0]
    assert card["data"]["planApproval"] is False
    assert sess.answer(card["data"]["elicitationId"], "cancel") == {"ok": True, "status": "cancelled"}
    assert not any(c[0] == "cancel" for c in client.calls)
    gate.set()
    sess.wait_idle(timeout=5)
    sess.close()


def test_mode_switch_is_refused_while_a_question_is_open_or_a_turn_runs(tmp_path):
    """Live 13.10.2026: plan mode switched off under an open plan card —
    the turn hung for the full prompt timeout."""
    gate = threading.Event()
    client = ElicitingClient(session_result=MODE_RESULT, turns=[{"gate": gate}])
    sess = make_session(tmp_path, client, elicitation=True)
    sess.start()
    sess.prompt("x")
    _wait_busy(sess)
    assert sess.config("mode", "default") == {"ok": False, "error": "busy"}
    client.ask(33, PLAN_PARAMS)
    assert sess.config("mode", "default") == {"ok": False, "error": "question_open"}
    assert sess.config("mode", "plan") == {"ok": False, "error": "question_open"}
    assert not any(c[0] == "set_config_option" and c[2] == "mode" for c in client.calls)
    # other options stay switchable (the thinking chip works mid-turn)
    assert sess.config("thinking", "high")["ok"] is True
    gate.set()
    sess.wait_idle(timeout=5)
    assert sess.config("mode", "plan")["ok"] is True
    sess.close()


def test_ctl_shim_knows_the_answer_op():
    import acp_chat_ctl

    assert "answer" in acp_chat_ctl.OPS


if __name__ == "__main__":
    import tempfile

    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            if fn.__code__.co_argcount:
                with tempfile.TemporaryDirectory() as d:
                    fn(Path(d))
            else:
                fn()
            print("PASS", name)


@pytest.mark.parametrize("prop, good, bad", [
    ({"type": "string", "enum": []}, [], ["", "x"]),
    ({"type": "string", "oneOf": []}, [], ["", "x"]),
    ({"type": "string", "enum": ["a", "b"], "oneOf": [{"const": "b"}, {"const": "c"}]}, ["b"], ["a", "c"]),
    ({"type": "string", "enum": ["a"], "oneOf": [{"const": "c"}]}, [], ["a", "c"]),
    ({"type": "string"}, ["anything", ""], [1]),
    ({"type": "array", "items": {"anyOf": []}}, [[]], [["x"], "x"]),
    ({"type": "array", "items": {"anyOf": [{"const": "a"}]}}, [["a"], []], [["b"], ["a", "b"], [1]]),
    ({"type": "array", "items": {}}, [[]], [["x"], [1]]),
    ({"type": "array"}, [[]], [["x"], "x"]),
], ids=["no enum", "no oneOf", "both", "both and nothing in common", "free text", "no anyOf", "anyOf", "no list", "no items"])
def test_only_what_is_offered_is_an_answer(prop, good, bad):
    """A list of choices with nothing in it offers nothing. No list at all
    is free text; where several are to be chosen it is nothing, too."""
    schema = {"type": "object", "properties": {"q": prop}, "required": ["q"]}
    assert [acp_chat.validate_content(schema, {"q": v}) for v in good] == [None] * len(good)
    assert all(acp_chat.validate_content(schema, {"q": v}) for v in bad)


def test_the_form_keeps_what_was_offered():
    clean = acp_chat.clean_schema({"type": "object", "properties": {
        "words": {"type": "array", "items": {"type": "string", "enum": ["a", "b", 3]}}, "empty": {"type": "array", "items": {"enum": []}},
        "none": {"type": "array", "items": {"anyOf": []}}, "free": {"type": "array", "items": {"type": "string"}}, "nothing": {"type": "array"}}})
    assert [c["const"] for c in clean["properties"]["words"]["items"]["anyOf"]] == ["a", "b"]
    assert acp_chat.validate_content(clean, {"words": ["b", "a"]}) is None and acp_chat.validate_content(clean, {"words": ["c"]})
    for name in ("empty", "none", "free", "nothing"):
        assert acp_chat.validate_content(clean, {name: []}) is None and acp_chat.validate_content(clean, {name: ["x"]})
