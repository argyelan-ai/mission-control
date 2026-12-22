#!/usr/bin/env python3
"""The mapper from the ACP wire to the journal, on every recording of the
replay bench and on what no recording shows.

The gate (etappe 1): today's sink and the journal give a reader the same chat
in every case, or the difference is in the reviewed list; and the journal
keeps its own promises whatever the interruption."""
from __future__ import annotations

import json
import random
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import acp_journal_mapper  # noqa: E402
import chat_journal  # noqa: E402
from acp_journal_mapper import JournalMapper  # noqa: E402
from replay_bench import chaos, recording, runner  # noqa: E402
from replay_bench.compare import diff_views  # noqa: E402
from replay_bench.journal_side import JournalSide, as_transcript  # noqa: E402
from replay_bench.known_differences import KNOWN_DIFFERENCES  # noqa: E402
from replay_bench.model import Restart  # noqa: E402
from replay_bench.sink_side import TodaySide  # noqa: E402

RPC = HERE.parent / "rpc"
SPEC = HERE.parents[2] / "docs" / "specs" / "chat-journal.md"
RECORDINGS = {p.stem: p for p in recording.discover(RPC)}


@pytest.fixture(scope="module")
def scenarios():
    return {name: recording.load_recording(p) for name, p in RECORDINGS.items()}


# ---- the gate ----------------------------------------------------------------


def test_today_and_the_journal_show_the_same_chat_or_the_difference_is_explained(scenarios):
    report = runner.bench(TodaySide, JournalSide, scenarios.values(), KNOWN_DIFFERENCES, range(3))
    assert len(report.cases) > 1000
    assert report.unexplained == [], report.summary()
    assert runner.vanished(report, KNOWN_DIFFERENCES) == []


@pytest.mark.parametrize("name", sorted(RECORDINGS))
def test_a_restart_at_any_line_and_the_last_state_rule(scenarios, name):
    """The picture after a restart is that of the undisturbed run, and a step
    shows what the wire said last."""
    assert runner.self_check(JournalSide, scenarios[name], range(2)) == []


@pytest.mark.parametrize("name", sorted(RECORDINGS))
def test_a_repeated_line_adds_nothing_unless_it_is_text(scenarios, name):
    ops = scenarios[name].ops

    def is_text(op):
        return "chunk" in str((op.payload.get("update") or {}).get("sessionUpdate"))

    clean = runner.run_plan(JournalSide, scenarios[name], chaos.clean_plan(ops))
    for seed in range(10):
        plan, seen = [], set()
        for op in chaos.repeat_plan(ops, random.Random(seed), 4):
            if not (is_text(op) and op.op_id in seen) and not (op.kind == "update" and op.op_id in seen
                    and op.payload["update"].get("sessionUpdate") == "plan"):
                plan.append(op)
            seen.add(op.op_id)
        assert diff_views(clean, runner.run_plan(JournalSide, scenarios[name], plan)) == [], seed


class _FirstDoneWins(JournalSide):
    def apply(self, op):
        update = op.payload.get("update") or {}
        if update.get("sessionUpdate") == "tool_call_update":
            self._done = getattr(self, "_done", set())
            if update["toolCallId"] in self._done:
                return
            if update.get("status") == "completed":
                self._done.add(update["toolCallId"])
        super().apply(op)


class _ForgetsTheOpenText(JournalSide):
    def restart(self):
        self._map.journal.open_path.unlink(missing_ok=True)
        super().restart()


class _LosesTheEnd(JournalSide):
    def apply(self, op):
        if op.kind != "turn_end":
            super().apply(op)


class _DropsThoughts(JournalSide):
    def apply(self, op):
        if (op.payload.get("update") or {}).get("sessionUpdate") != "agent_thought_chunk":
            super().apply(op)


@pytest.mark.parametrize("wrong", [_FirstDoneWins, _ForgetsTheOpenText, _LosesTheEnd, _DropsThoughts])
def test_the_gate_notices_a_journal_that_is_wrong(scenarios, wrong):
    some = [scenarios[n] for n in ("10-subagent", "acp-cancel-mid-turn", "25-queued-message")]
    report = runner.bench(TodaySide, wrong, some, KNOWN_DIFFERENCES, range(2))
    found = report.unexplained or runner.vanished(report, KNOWN_DIFFERENCES)
    broken = [p for s in some for p in runner.self_check(wrong, s, range(2))]
    assert found or broken


# ---- what stands in the file --------------------------------------------------


def lines_of(scenario, plan, tmp_path):
    side = JournalSide(tmp_path, scenario)
    for item in plan:
        side.restart() if isinstance(item, Restart) else side.apply(item)
    return side, side.lines()


@pytest.mark.parametrize("name", sorted(RECORDINGS))
def test_the_file_keeps_the_rules_of_its_format(scenarios, name, tmp_path):
    side, lines = lines_of(scenarios[name], scenarios[name].ops, tmp_path)
    spec = SPEC.read_text(encoding="utf-8")
    assert lines[0]["type"] == "opened"
    open_turns, ended, places = set(), set(), {}
    for line in lines:
        assert re.search(rf'"type":"{line["type"]}"|`{line["type"]}`', spec), line["type"]
        if line["type"] == "turn_started":
            open_turns.add(line["turn"])
        elif line["type"] == "turn_ended":
            open_turns.remove(line["turn"])
            ended.add(line["turn"])
        elif line["type"] == "entry":
            assert line["turn"] not in ended, "nothing of a turn after its end"
            assert f'`{line["kind"]}`' in spec
            assert places.setdefault(line["key"], line["ts"]) == line["ts"], "a place never moves"
            assert "incomplete" not in line["data"] or name.startswith("23")
    assert len(set(places.values())) == len(places), "no two things at one place"
    raw = side._map.journal.path.read_text(encoding="utf-8")
    wire_ids = {str((op.payload.get("update") or {}).get("messageId")) for op in scenarios[name].ops} - {"None"}
    assert not [i for i in wire_ids if i in raw], "the wire's message id is never written"


@pytest.mark.parametrize("name", ["23-long-text-daemon-restart", "acp-many-chunks"])
def test_growing_text_is_never_in_the_journal(scenarios, name, tmp_path):
    ops = scenarios[name].ops
    cut = max(i for i, o in enumerate(ops[:150])
              if (o.payload.get("update") or {}).get("sessionUpdate") == "agent_message_chunk")
    side, lines = lines_of(scenarios[name], ops[:cut + 1], tmp_path)
    assert not [x for x in lines if x.get("kind") == "message" and x["data"]["role"] == "assistant"]
    growing = json.loads(side._map.journal.open_path.read_text())["prompt"]["text"]
    side._map.interrupt("next_start")
    last = [x for x in side.lines() if x["type"] == "entry"][-1]
    assert last["key"] == growing["key"] and last["data"]["text"] == growing["text"]
    assert last["data"]["incomplete"] is True and len(growing["text"]) > 1000
    assert not side._map.journal.open_path.exists()


@pytest.mark.parametrize("name", sorted(RECORDINGS))
def test_a_cut_at_any_line_leaves_nothing_open(scenarios, name, tmp_path):
    """The daemon is killed after line k and the next one starts: every turn
    has its end, every request its answer, every step its last state, and no
    word that was on the wire is lost."""
    ops = scenarios[name].ops
    for k in range(1, len(ops) + 1, max(1, len(ops) // 40)):
        side, _ = lines_of(scenarios[name], [*ops[:k], Restart()], tmp_path / str(k))
        side._map.interrupt("next_start")
        lines, last = side.lines(), {}
        for line in lines:
            if line["type"] == "entry":
                last[line["key"]] = line
        count = [x["type"] for x in lines].count
        assert count("turn_started") == count("turn_ended")
        assert count("request_opened") == count("request_closed")
        assert not [x for x in last.values() if x["kind"] == "tool" and x["data"]["status"] == "running"]
        assert not side._map.journal.open_path.exists()
        written = "".join(x["data"].get("text", "") for x in sorted(last.values(), key=lambda x: x["ts"]))
        for op in ops[:k]:
            update = op.payload.get("update") or {}
            if update.get("sessionUpdate") in ("agent_message_chunk", "agent_thought_chunk"):
                assert update["content"].get("text", "").strip() in written


def test_every_message_of_a_recording_with_reports_has_its_native_id(scenarios, tmp_path):
    for name in [n for n in RECORDINGS if n[:2] in ("24", "25", "26", "27", "28")]:
        _, lines = lines_of(scenarios[name], scenarios[name].ops, tmp_path / name)
        named = {k for x in lines if x["type"] == "ref" for k in x["keys"]} \
            | {x["key"] for x in lines if x["type"] == "entry" and x["native_ref"]}
        keys = {x["key"] for x in lines if x["type"] == "entry" and x["kind"] in ("message", "thinking", "tool")}
        assert keys and keys - named == set(), name


# ---- by hand --------------------------------------------------------------------


@pytest.fixture
def m(tmp_path):
    now = [1_800_000_000_000]
    journal = chat_journal.ChatJournal(chat_journal.journal_dir(tmp_path), "s1", clock=lambda: now[0])
    mapper = JournalMapper(journal, media=lambda name, data: True, open_interval_ms=0)
    mapper.now = now
    return mapper


def written(m, type_=None):
    return [x for x in chat_journal.read_lines(m.journal.path) if type_ in (None, x["type"])]


def chunk(m, text, wire="w1", kind="agent_message_chunk"):
    m.update({"update": {"sessionUpdate": kind, "messageId": wire, "content": {"type": "text", "text": text}}})


def tool(m, call="c1", **update):
    kind = "tool_call_update" if "status" in update else "tool_call"
    m.update({"update": {"sessionUpdate": kind, "toolCallId": call, **update}})


def report(m, role, id_, run="r1", session="s1", **more):
    m.report({"type": "message", "session": session, "run": run, "id": id_, "parent": None,
              "role": role, **more})


def test_a_step_that_goes_on_after_done_runs_again_and_ends_with_the_turn(m):
    m.turn_started("go")
    tool(m, name="task", title="t", rawInput={})
    tool(m, status="completed", rawOutput={"content": [{"type": "text", "text": "started"}]})
    tool(m, status="in_progress", rawOutput={"content": [{"type": "text", "text": "step 1"}], "details": {
        "progress": [{"id": "Sub", "agent": "task", "status": "running", "assignment": "do it",
                      "resolvedThinkingLevel": "low", "toolCount": 2, "recentOutput": ["secret"]}]}})
    tool(m, status="in_progress", rawOutput={"content": [{"type": "text", "text": "step 2"}]})
    states = [(x["data"]["status"], x["data"]["result"]) for x in written(m, "entry") if x["kind"] == "tool"]
    assert states == [("running", None), ("done", "started"), ("running", "step 1")], "progress is no line"
    m.turn_ended("completed")
    last = [x for x in written(m, "entry") if x["kind"] == "tool"][-1]["data"]
    assert (last["status"], last["result"]) == ("unfinished", "step 2")
    assert last["helpers"] == [{"id": "Sub", "agent": "task", "status": "running", "task": "do it",
                                "effort": "low", "tools": 2}]
    before = len(written(m))
    tool(m, status="completed")
    assert len(written(m)) == before, "a step is final when its turn is"


def test_a_report_before_its_words_waits_for_them(m):
    m.turn_started("go", message_id="m1")
    report(m, "user", "u1")
    report(m, "assistant", "a1", text="Hello you", calls=[{"id": "c1"}])
    chunk(m, "Hello ")
    chunk(m, "you")
    assert [x["keys"] for x in written(m, "ref")] == [["msg:m1"]]
    tool(m, name="bash", rawInput={"command": "ls"})
    text, step = [x for x in written(m, "entry") if x["kind"] in ("message", "tool")][-2:]
    ref = written(m, "ref")[-1]
    assert (ref["native_ref"], ref["keys"]) == ("a1", [text["key"], step["key"]])


def test_a_report_after_the_end_of_the_turn_still_finds_its_words(m):
    m.turn_started("go")
    report(m, "user", "u1")
    chunk(m, "Hi")
    m.prompt_answered()
    m.turn_ended("completed")
    report(m, "assistant", "a1", text="Hi")
    assert written(m, "ref")[-1]["keys"] == [[x for x in written(m, "entry")][-1]["key"]]
    assert len(written(m, "turn_started")) == 1, "a late report begins no turn"


def test_reports_of_a_sub_agent_are_not_the_chats(m):
    m.turn_started("go")
    report(m, "assistant", "x1", session="sub", run="r9", text="inner")
    m.prompt_answered()
    m.turn_ended("completed")
    report(m, "custom", "x2", session="sub", run="r10", custom="async-result", text="inner")
    assert written(m, "ref") == [] and len(written(m, "turn_started")) == 1


def test_a_run_nobody_asked_for_is_a_turn_of_its_own(m):
    m.turn_started("go")
    report(m, "user", "u1")
    m.prompt_answered()
    # The daemon is still finishing its turn when omp goes on by itself.
    report(m, "custom", "n1", run="r2", custom="async-result", text="job X has completed")
    m.turn_ended("completed")
    report(m, "assistant", "a2", run="r2", text="I look", stop="toolUse", usage={"input": 5, "output": 2},
           calls=[{"id": "c7", "name": "bash", "input": {"command": "ls"}}])
    report(m, "toolResult", "t2", run="r2", call="c7", text="a.txt")
    report(m, "assistant", "a3", run="r2", thought="so", text="Done", stop="stop", usage={"input": 6, "output": 3})
    own = written(m, "turn_started")[1]
    assert own["trigger"] == "harness" and own["message"] is None
    assert own["cause"] == {"kind": "async-result", "native_ref": "n1", "text": "job X has completed"}
    mine = [x for x in written(m, "entry") if x["turn"] == own["turn"]]
    assert [(x["kind"], x["native_ref"], x["data"].get("status") or x["data"]["text"]) for x in mine] == [
        ("message", "a2", "I look"), ("tool", "a2", "running"), ("tool", "a2", "done"),
        ("thinking", "a3", "so"), ("message", "a3", "Done")]
    end = written(m, "turn_ended")[-1]
    assert (end["turn"], end["reason"], end["usage"]) == (own["turn"], "completed", {"input": 11, "output": 5})


def test_the_harness_trying_again_by_itself_stays_one_turn(m):
    report(m, "custom", "n1", run="r1", custom="async-result", text="done")
    for i in range(4):
        report(m, "assistant", f"e{i}", run=f"r{i + 1}", stop="error", error="connection refused")
        m.now[0] += 40_000
        m.settle_own()
    assert written(m, "turn_ended") == []
    m.now[0] += acp_journal_mapper.OWN_RETRY_MS
    m.settle_own()
    assert [x["reason"] for x in written(m, "turn_ended")] == ["error"]
    assert [x["data"]["text"] for x in written(m, "entry")] == ["connection refused"]
    assert len(written(m, "turn_started")) == 1


def test_a_stopped_turn_of_its_own_ends_only_when_its_helpers_have(m):
    report(m, "custom", "n1", custom="async-result", text="done")
    m.stop_begins()
    report(m, "assistant", "a1", stop="aborted", text="half")
    assert written(m, "turn_ended") == []
    m.stop_settled(False, "process")
    end = written(m, "turn_ended")[-1]
    assert (end["reason"], end["code"], end["background"]) == ("error", "stop_incomplete", "process")


def test_a_new_run_of_ours_ends_one_whose_end_nobody_saw(m):
    report(m, "custom", "n1", custom="async-result", text="done")
    m.turn_started("next")
    report(m, "user", "u2", run="r2")
    assert [(x["reason"], x["code"]) for x in written(m, "turn_ended")] == [("interrupted", "no_end_seen")]
    assert m.prompt is not None and m.own is None


def test_a_request_ends_with_its_turn_and_an_answer_after_that_is_none(m):
    m.turn_started("go")
    chunk(m, "I ask")
    m.question_opened("el-1", "Which?", {"type": "object", "properties": {"q": {"type": "string"}}})
    key = m.permission_opened({"toolCall": {"toolCallId": "c1", "title": "ls", "kind": "execute"},
                               "options": [{"optionId": "allow_once", "name": "Allow"}]}, auto=False)
    m.request_closed("el-1", "answered", answer={"q": "red"})
    m.turn_ended("cancelled")
    m.request_closed(key, "answered", answer="allow_once")
    assert [(x["key"], x["status"], x["answer"]) for x in written(m, "request_closed")] == [
        ("req:el-1", "answered", {"q": "red"}), (f"req:{key}", "expired", None)]


def test_the_state_line_has_only_what_changed(m):
    options = [{"id": "model", "currentValue": "a"}]
    m.state(model="a", effort="low", options=options)
    options[0]["currentValue"] = "b"  # the daemon changes its list in place
    m.state(model="a", effort="low", options=options)
    m.state(model="a", effort="low", options=options)
    assert [set(x) - {"n", "at", "type"} for x in written(m, "state")] == [
        {"model", "effort", "options"}, {"options"}]
    m.forget_state()
    m.state(model="a")
    assert written(m, "state")[-1]["model"] == "a"


def test_a_long_result_and_a_picture(m, tmp_path):
    import base64

    m.turn_started("go")
    tool(m, name="read", title="r", rawInput={"path": "a.png"})
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    tool(m, status="completed", rawOutput={"content": [
        {"type": "text", "text": "a" * 100_000 + "END"},
        {"type": "image", "data": base64.b64encode(png).decode(), "mimeType": "image/png"}]})
    data = written(m, "entry")[-1]["data"]
    assert data["result"].endswith("END") and len(data["result"]) < 70_000 and data["result_chars"] == 100_003
    assert data["images"][0]["file"] == f"media/{data['images'][0]['sha256']}.png"
    assert base64.b64encode(png).decode() not in m.journal.path.read_text()


def test_messages_that_wait_are_lost_with_the_process_and_only_those(m, tmp_path):
    m.message_accepted("m1", "one")
    m.message_accepted("m2", "two", queued=True)
    m.message_accepted("m3", "three", queued=True)
    m.message_dropped("m3", "withdrawn")
    m.turn_started("one", message_id="m1")
    again = JournalMapper(chat_journal.ChatJournal(m.journal.path.parent, "s1"))
    again.restore()
    again.interrupt("next_start")
    assert [(x["id"], x["status"]) for x in written(m, "message") if x["status"] != "accepted"] == [
        ("m3", "withdrawn"), ("m2", "lost")]


def test_the_reading_rules_put_lines_in_the_order_of_the_chat(m):
    m.turn_started("go")
    chunk(m, "I think", kind="agent_thought_chunk")
    m.permission_opened({"toolCall": {"toolCallId": "c1", "title": "ls"}, "options": []}, auto=False)
    tool(m, name="bash", title="ls", rawInput={})
    m.turn_ended("completed")
    order = [x["type"] + (":" + x["message"]["content"][0]["type"] if x["type"] == "message"
             and x["message"]["content"] else "") for x in as_transcript(written(m))]
    assert order.index("message:thinking") < order.index("custom_message") < order.index("message:toolCall")
