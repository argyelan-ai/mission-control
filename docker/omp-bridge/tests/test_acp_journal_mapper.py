#!/usr/bin/env python3
"""The mapper from the ACP wire to the journal, on every recording of the
replay bench and on what no recording shows.

The gate (etappe 1): today's sink and the journal give a reader the same chat
in every case, or the difference is in the reviewed list; and the journal
keeps its own promises whatever the interruption."""
from __future__ import annotations

import ast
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


class _EndsAtTheFirstReply(JournalSide):
    """What the first version did with two helpers: the second reply came
    after the end of the turn and was gone without a word."""

    def apply(self, op):
        if op.kind == "report" and op.payload.get("run") in getattr(self, "_done", set()):
            return
        super().apply(op)
        if op.kind == "report" and op.payload.get("stop") == "stop" and self._map.prompt is None:
            self._done = getattr(self, "_done", set()) | {op.payload.get("run")}


class _DropsThoughts(JournalSide):
    def apply(self, op):
        if (op.payload.get("update") or {}).get("sessionUpdate") != "agent_thought_chunk":
            super().apply(op)


@pytest.mark.parametrize("wrong", [_FirstDoneWins, _ForgetsTheOpenText, _LosesTheEnd, _DropsThoughts,
                                   _EndsAtTheFirstReply])
def test_the_gate_notices_a_journal_that_is_wrong(scenarios, wrong):
    some = [scenarios[n] for n in ("10-subagent", "acp-cancel-mid-turn", "25-queued-message",
                                      "29-two-helpers-one-after-the-other")]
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
        if line["type"] == "ref" and not line["keys"]:
            assert line["role"] == "assistant" and line["stop"] in ("error", "aborted")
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
    for name in [n for n in RECORDINGS if n[:2] in ("24", "25", "26", "27", "28", "29", "30", "31", "32")]:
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
    assert not [x for x in written(m, "entry") if x["native_ref"]]
    tool(m, name="bash", rawInput={"command": "ls"})
    text, step = [x for x in written(m, "entry") if x["kind"] in ("message", "tool")][-2:]
    ref = written(m, "ref")[-1]
    assert (ref["native_ref"], ref["keys"]) == ("a1", [text["key"], step["key"]])


def test_files_read_along_stand_between_the_message_and_the_answer(m):
    m.turn_started("look at @a.txt", message_id="m1")
    report(m, "user", "u1")
    report(m, "fileMention", "f1", text="", files=[{"name": "a.txt", "lines": 2}, {"name": "pic.png"}])
    chunk(m, "I see")
    report(m, "assistant", "a1", text="I see")
    m.turn_ended("completed")
    said = written(m, "entry")
    assert [x["kind"] for x in said] == ["message", "notice", "message"]
    assert (said[1]["data"], said[1]["native_ref"]) == (
        {"code": "file_mention", "text": "a.txt (2)\npic.png", "data": {"files": 2}}, "f1")
    assert [x["keys"] for x in written(m, "ref") if x["native_ref"] == "f1"] == [[said[1]["key"]]]
    assert [x["ts"] for x in said] == sorted(x["ts"] for x in said)


@pytest.mark.parametrize("files, text", [
    (None, None), ([], None), ("x", None), ([None, {"name": 5}], None),
    ([{"name": "/home/x/far.txt", "lines": True}, {"name": "a\nb.txt", "lines": -1}], "far.txt\na b.txt"),
    ([{"name": "n" * 900, "lines": 1}], "n" * 200 + " (1)")])
def test_a_report_about_files_that_is_not_well_formed(m, files, text):
    """The mapper keeps the rule by itself: a name, never a path from outside."""
    m.turn_started("go")
    report(m, "fileMention", "f1", text="CONTENT", files=files)
    m.turn_ended("completed")
    found = [x["data"]["text"] for x in written(m, "entry") if x["kind"] == "notice"]
    assert found == ([text] if text else []) and "CONTENT" not in str(written(m))


def test_files_reported_after_the_turn_are_shown_too(m):
    m.turn_started("go")
    report(m, "user", "u1")
    m.prompt_answered()
    m.turn_ended("completed")
    report(m, "fileMention", "f1", files=[{"name": "a.txt", "lines": 2}])
    assert [x["data"]["text"] for x in written(m, "entry") if x["kind"] == "notice"] == ["a.txt (2)"]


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
    refs = [x for x in written(m, "ref") if x["turn"] == own["turn"]]
    assert [(x["native_ref"], x["usage"]) for x in refs if x["role"] == "assistant"] == [
        ("a2", {"input": 5, "output": 2}), ("a3", {"input": 6, "output": 3})]
    assert own["cause"] == {"kind": "async-result", "native_ref": "n1", "text": "job X has completed"}
    mine = [x for x in written(m, "entry") if x["turn"] == own["turn"]]
    assert [(x["kind"], x["native_ref"], x["data"].get("status") or x["data"]["text"]) for x in mine] == [
        ("message", "a2", "I look"), ("tool", "a2", "running"), ("tool", "a2", "done"),
        ("thinking", "a3", "so"), ("message", "a3", "Done")]
    end = written(m, "turn_ended")[-1]
    assert (end["turn"], end["reason"], end["usage"]) == (own["turn"], "completed", {"input": 11, "output": 5})


def _note(m, id_, run, custom="plan-mode-context"):
    report(m, "custom", id_, run=run, custom=custom, hidden=True, by="agent", text="Plan mode active.")


def _whose(m) -> list[tuple]:
    return [(x["trigger"], (x.get("cause") or {}).get("kind")) for x in written(m, "turn_started")]


def test_a_note_for_the_model_before_the_message_is_part_of_its_turn(m):
    """As omp 18.14.2 stored it on 23 December: the note 20 ms before the
    message, in one run; then the reply, a reminder, a second try."""
    turn = m.turn_started("One word: compass", message_id="m1")
    _note(m, "e8ab8ac3", "r1")
    _note(m, "bb", "r1", "goal-mode-context")
    report(m, "custom", "cc", custom="image-attachment-description", hidden=True, by="user", text="A red square.")
    report(m, "user", "6b1ce7f3", text="One word: compass")
    report(m, "custom", "dd", custom="image-attachment-description", hidden=True, by="user", text="A blue one.")
    chunk(m, "compass", wire="w1")
    report(m, "assistant", "6dc57d73", text="compass", stop="stop")
    _note(m, "aa", "r2", "resolve-reminder")
    report(m, "assistant", "02f827ea", run="r2", text="As I said.", stop="stop")
    chunk(m, "As I said.", wire="w2")
    m.prompt_answered()
    m.reply_done()
    m.turn_ended("completed")
    assert _whose(m) == [("message", None)] and [x["turn"] for x in written(m, "turn_ended")] == [turn]
    assert [(x["kind"], x["data"]["text"]) for x in written(m, "entry")] == [
        ("message", "One word: compass"), ("message", "compass"), ("message", "As I said.")], "all once, and no note"
    refs = {x["native_ref"]: x["keys"] for x in written(m, "ref")}
    assert refs["6b1ce7f3"] == ["msg:m1"] and refs["6dc57d73"] and refs["02f827ea"] and refs["e8ab8ac3"] == refs["aa"] == refs["cc"] == refs["dd"] == []


def test_a_note_while_our_prompt_is_out_decides_at_once(m):
    """What follows it may be reported after the reply has ended."""
    m.turn_started("one", message_id="m1")
    report(m, "user", "u1")
    _note(m, "n1", "r2", "resolve-reminder")
    m.prompt_answered()
    report(m, "assistant", "a2", run="r2", stop="aborted")
    assert _whose(m) == [("message", None)]


def test_a_note_that_comes_after_the_last_reply_waits_for_what_follows(m):
    m.turn_started("one")
    report(m, "user", "u1")
    m.prompt_answered()
    m.turn_ended("completed")
    _note(m, "n1", "r2")
    assert len(written(m, "turn_started")) == 1, "nobody can say yet whose run it is"
    report(m, "custom", "n2", run="r2", custom="async-result", text="done", by="agent")
    report(m, "assistant", "a2", run="r2", text="It is done.", stop="stop")
    _note(m, "n3", "r3", "goal-continuation")
    report(m, "assistant", "a3", run="r3", text="I go on.", stop="stop")
    assert _whose(m)[1:] == [("harness", "async-result"), ("harness", "goal-continuation")]
    _note(m, "n4", "r4")
    report(m, "assistant", "a5", run="r5", text="More.", stop="stop")
    assert _whose(m)[-1] == ("harness", None), "a note of another run is not its cause"
    _note(m, "n6", "r6")
    m.turn_started("two", message_id="m2")
    report(m, "user", "u2", run="r6")
    assert len(_whose(m)) == 5
    assert [(x["native_ref"], x["keys"]) for x in written(m, "ref")][-2:] == [("n6", []), ("u2", ["msg:m2"])]


def test_a_helper_that_was_quicker_than_the_message_has_its_own_turn(m):
    ours = m.turn_started("two", message_id="m2")
    _note(m, "n1", "r1")
    report(m, "custom", "n2", run="r1", custom="async-result", text="done", by="agent")
    report(m, "assistant", "a1", run="r1", text="It is done.", stop="stop")
    _note(m, "n3", "r2")
    report(m, "user", "u2", run="r2")
    report(m, "assistant", "a2", run="r2", text="Two.", stop="stop")
    chunk(m, "Two.")
    m.reply_done()
    assert _whose(m) == [("message", None), ("harness", "async-result")]
    assert [x["turn"] for x in written(m, "ref") if x["native_ref"] in ("u2", "a2")] == [ours, ours]


@pytest.mark.parametrize("noted", [True, False])
def test_omp_goes_on_by_itself_just_as_our_message_is_out(m, noted):
    """Its run began with nothing but a note, and is reported late."""
    ours = m.turn_started("two", message_id="m2")
    _note(m, "n1", "r1", "goal-continuation")
    report(m, "assistant", "a1", run="r1", text="I go on with the goal.", stop="stop")
    if noted:
        _note(m, "n2", "r2")
    report(m, "user", "u2", run="r2", text="two")
    chunk(m, "Two.")
    report(m, "assistant", "a2", run="r2", text="Two.", stop="stop")
    m.reply_done()
    assert _whose(m) == [("message", None), ("harness", "goal-continuation")]
    assert [x["data"]["text"] for x in written(m, "entry")] == ["two", "I go on with the goal.", "Two."]
    assert [x["turn"] for x in written(m, "ref") if x["native_ref"] in ("u2", "a2")] == [ours, ours]
    assert [x["reason"] for x in written(m, "turn_ended")] == ["completed"]


def test_an_answer_that_was_on_the_wire_is_ours_without_its_message(m):
    ours = m.turn_started("one", message_id="m1")
    _note(m, "n1", "r1")
    chunk(m, "One.")
    report(m, "assistant", "a1", text="One.", stop="stop")
    assert _whose(m) == [("message", None)] and {x["turn"] for x in written(m, "ref")} == {ours}


def test_a_note_after_the_last_answer_opens_no_turn(m):
    m.turn_started("one")
    report(m, "user", "u1")
    report(m, "assistant", "a1", text="One.", stop="stop")
    chunk(m, "One.")
    m.prompt_answered()
    _note(m, "n0", "r1")
    m.reply_done()
    m.turn_ended("completed")
    _note(m, "n1", "r1")
    report(m, "custom", "h1", run="r2", custom="async-result", text="done", by="agent")
    report(m, "assistant", "a2", run="r2", text="It is done.", stop="stop")
    _note(m, "n2", "r2")
    assert len(_whose(m)) == len(written(m, "turn_ended")) == 2, "nothing works any more"
    m.turn_started("two")
    report(m, "user", "u2", run="r3")
    _note(m, "n3", "r2")
    assert len(_whose(m)) == 3


def test_a_note_does_not_keep_a_turn_open_that_has_failed(m):
    report(m, "custom", "h1", custom="async-result", text="done", by="agent")
    report(m, "assistant", "a1", stop="error", error="connection refused")
    _note(m, "n1", "r1")
    m.now[0] += acp_journal_mapper.OWN_RETRY_MS
    m.settle_own()
    assert [x["reason"] for x in written(m, "turn_ended")] == ["error"] and len(_whose(m)) == 1


def test_a_note_that_waits_names_its_helpers_at_once(m):
    m.report({"type": "message", "session": "s1", "run": "r1", "id": "n1", "role": "custom", "custom": "x", "hidden": True,
              "text": "x", "details": {"jobs": [{"agentId": "H", "type": "task", "status": "completed"}]}})
    assert [(x["id"], x["status"]) for x in written(m, "helper")] == [("H", "done")] and _whose(m) == []


@pytest.mark.parametrize("noted", [True, False])
def test_reports_of_the_first_turn_that_come_when_the_second_message_is_out(m, noted):
    first = m.turn_started("one", message_id="m1")
    chunk(m, "One.")
    m.prompt_answered()
    m.reply_done()
    m.turn_ended("completed")
    second = m.turn_started("two", message_id="m2")
    if noted:
        _note(m, "n1", "r1")
    report(m, "user", "u1", run="r1", text="Context of MC.\n\none")
    report(m, "assistant", "a1", run="r1", text="One.", stop="stop")
    report(m, "user", "u2", run="r2", text="two")
    chunk(m, "Two.", wire="w2")
    report(m, "assistant", "a2", run="r2", text="Two.", stop="stop")
    m.reply_done()
    assert {x["native_ref"]: x["turn"] for x in written(m, "ref") if x["role"] != "custom"} == {
        "u1": first, "a1": first, "u2": second, "a2": second}
    assert [x["data"]["text"] for x in written(m, "entry")] == ["one", "One.", "two", "Two."] and len(_whose(m)) == 2


def test_a_turn_whose_words_nobody_knows_claims_no_message(m):
    """It was taken over from a daemon that did not keep them."""
    m.turn_started("one", message_id="m1")
    m.prompt.pop("asked")
    m.turn_ended("cancelled")
    m.turn_started("/skill:demo", message_id="m2")
    report(m, "custom", "s1", custom="skill-prompt", by="user", text="Do as the skill says.")
    assert written(m, "ref")[-1]["keys"] == ["msg:m2"]


def test_the_same_words_again_are_the_message_that_is_out(m):
    """The first one was stopped before omp had it."""
    m.turn_started("go on", message_id="m1")
    m.turn_ended("cancelled")
    m.turn_started("go on", message_id="m2")
    report(m, "user", "u2", text="go on")
    assert written(m, "ref")[-1]["keys"] == ["msg:m2"]


def test_a_message_that_is_reported_when_its_turn_is_over(m):
    turn = m.turn_started("one", message_id="m1")
    _note(m, "n1", "r1")
    m.prompt_answered()
    m.turn_ended("cancelled")
    report(m, "user", "u1", run="r1", text="one")
    assert _whose(m) == [("message", None)] and [(x["turn"], x["keys"]) for x in written(m, "ref")][-1] == (turn, ["msg:m1"])


def test_a_note_ends_a_turn_of_omps_own_as_the_message_did(m):
    report(m, "custom", "n1", custom="async-result", text="done")
    m.turn_started("next")
    _note(m, "n2", "r2")
    report(m, "user", "u2", run="r2")
    assert [(x["reason"], x["code"]) for x in written(m, "turn_ended")] == [("interrupted", "no_end_seen")] and m.own is None


def test_a_skill_the_operator_calls_is_his_message(m):
    m.turn_started("/skill:demo now", message_id="m1")
    report(m, "custom", "s1", custom="skill-prompt", by="user", text="Do as the skill says.")
    report(m, "assistant", "a1", text="Done.", stop="stop")
    chunk(m, "Done.")
    m.reply_done()
    assert _whose(m) == [("message", None)] and written(m, "ref")[0]["keys"] == ["msg:m1"]
    assert "as the skill says" not in json.dumps(written(m)), "the chat shows what he wrote"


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


@pytest.mark.parametrize("message, fields, counts", [
    ("Answer 2 questions", ["q0", "q0__other", "q1", "q1__other"], True), ("Answer 2 questions", ["q0", "q1__other"], True),
    ("Answer 3 questions", ["q0", "q1"], False), ("Answer 2 questions.", ["q0", "q1"], False),
    ("Answer 1 questions", ["q0", "q0__other"], False), ("Answer 2 questions", ["value", "other"], False), ("Which?", ["q0", "q1"], False)])
def test_a_heading_that_only_counts_is_named(m, message, fields, counts):
    m.turn_started("go")
    m.question_opened("el-1", message, {"type": "object", "properties": {f: {"type": "string"} for f in fields}})
    m.question_due("el-1")
    (line,) = written(m, "request_opened")
    assert line["data"].get("counted") is (True if counts else None) and line["data"]["message"] == message


@pytest.mark.parametrize("code, reason", [("restarted", "restarted"), ("process_exit", "process_exit"), ("no_end_seen", "turn_ended")])
def test_a_request_says_why_nobody_can_answer_it_any_more(m, code, reason):
    m.turn_started("go")
    m.permission_opened({"toolCall": {"toolCallId": "c1", "title": "ls"}, "options": []}, auto=False)
    m.interrupt("next_start", code)
    assert [x["reason"] for x in written(m, "request_closed")] == [reason]


def test_the_key_of_a_permission_fits_into_an_address(m):
    m.turn_started("go")
    key = m.permission_opened({"toolCall": {"toolCallId": "call/1 ?#%é", "title": "ls"}, "options": []}, auto=False)
    turn, call = key.removeprefix("perm:").split(":", 1)
    assert call == "call_1_____" and not set(key) & set("/ ?#%")


def test_a_permission_asked_again_is_another_request(m):
    def ask(command):
        return m.permission_opened({"toolCall": {"toolCallId": "c1", "rawInput": {"command": command}},
                                    "options": [{"optionId": "a", "kind": "allow_always"}]}, auto=False)

    m.turn_started("go")
    first = ask("ls")
    assert ask("ls") == first and len(written(m, "request_opened")) == 1, "the same line twice, and it is open"
    assert ask("rm") == first + ":2"
    m.request_closed(first + ":2", "expired")
    assert ask("rm") == first + ":3" and ask("ls") == first + ":4", "never an id that was used"
    assert written(m, "request_opened")[0]["data"]["choices"][0]["covers"] == {"tool": None, "until": "session"}


def test_a_call_named_like_the_second_asking_of_another_gets_an_id_of_its_own(m):
    def ask(call, command="ls"):
        return m.permission_opened({"toolCall": {"toolCallId": call, "rawInput": {"command": command}}, "options": []}, auto=False)

    m.turn_started("go")
    ids = [ask("a"), ask("a", "rm"), ask("a:2"), ask("a", "cp"), ask("a:2", "mv"), ask("a?2"), ask("a_2")]
    assert len(set(ids)) == len(ids), ids
    assert ask("a:2", "mv") == ids[4], "the same line twice, and it is open"


def writes(m, chars, call="c1", **more):
    m.step_being_written({"type": "writing", "session": "s1", "run": "r1", "call": call, "tool": "write", "chars": chars, **more})


def begins(m, run="r1", message="go", native="u1"):
    """A turn whose message the harness has: then it is known whose run it is."""
    turn = m.turn_started(message)
    report(m, "user", native, run, text=message)
    return turn


def now_written(m, turn="prompt"):
    """In the file, where the views read it, and in the memory: always the same."""
    there = ((m.journal.read_open() or {}).get(turn) or {}).get("writing")
    assert (there is None) == ((getattr(m, turn) or {}).get("writing") is None)
    return there


def test_a_step_that_is_being_written_stands_in_the_open_state_only(m):
    turn = begins(m)
    writes(m, 4200)
    writes(m, 9000, path="big.txt")
    one = now_written(m)
    assert {k: one[k] for k in ("key", "tool", "path", "chars")} == {
        "key": f"tool:{turn}:c1", "tool": "write", "path": "big.txt", "chars": 9000}
    writes(m, 100)
    assert (now_written(m)["chars"], now_written(m)["path"], now_written(m)["ts"]) == (9000, "big.txt", one["ts"]), "it never goes back"
    lines = written(m)
    tool(m, "c1", kind="edit", rawInput={"path": "big.txt", "content": "x"})
    assert now_written(m) is None and written(m)[len(lines):][0]["key"] == one["key"], "the step takes its place"
    writes(m, 9001)
    assert now_written(m) is None, "told late"
    assert not any("writing" in json.dumps(x) for x in written(m)), "stored nowhere"


@pytest.mark.parametrize("then", ["another step", "words", "the turn ends"])
def test_a_step_that_never_comes_is_gone(m, then):
    begins(m)
    writes(m, 4200)
    if then == "another step":
        writes(m, 10, "c2")
        assert (now_written(m)["chars"], now_written(m)["key"][-3:]) == (10, ":c2"), "a new one has a key and a number of its own"
    elif then == "words":
        chunk(m, "Something else.")
        assert now_written(m) is None
    else:
        m.turn_ended("cancelled")
        assert now_written(m) is None


@pytest.mark.parametrize("odd", [{"session": "s2"}, {"call": None}, {"call": ""}, {"tool": "no such\nname"}, {"tool": "write\n"}, {"chars": 10 ** 10}, {"chars": 10 ** 4000}, {"tool": 1}, {"chars": "9"},
                                 {"chars": True}, {"chars": -1}, {"run": ["r1"]}, {"run": {}}, {"run": None}, {"run": "r2"}])
def test_what_is_odd_or_of_a_sub_agent_is_not_shown(m, odd):
    begins(m)
    m.step_being_written({"session": "s1", "run": "r1", "call": "c1", "tool": "write", "chars": 5, **odd})
    assert now_written(m) is None


def test_without_a_turn_there_is_nothing_to_show(m):
    writes(m, 5)
    assert now_written(m) is None and now_written(m, "own") is None


def test_the_next_daemon_does_not_say_that_somebody_writes(m, tmp_path):
    begins(m)
    writes(m, 4200)
    journal = chat_journal.ChatJournal(chat_journal.journal_dir(tmp_path), "s1", clock=lambda: m.now[0])
    anew = JournalMapper(journal, media=lambda name, data: True, open_interval_ms=0)
    anew.restore()
    assert (anew.prompt or {}).get("writing") is None


@pytest.mark.parametrize("field", ["path", "call", "tool"])
def test_half_a_sign_in_it_never_harms_the_journal(m, field):
    """Legal in JSON, illegal in UTF-8; any program can send it."""
    begins(m)
    wire_line = json.dumps({"session": "s1", "run": "r1", "call": "c1", "tool": "write", "path": "a", "chars": 5, field: "x\ud83d"})
    m.step_being_written(json.loads(wire_line))
    assert field == "tool" or now_written(m)["chars"] == 5, "and it is said"
    writes(m, 9, "c2", path="b.txt")
    chunk(m, "It goes on.")
    m.turn_ended("end_turn")
    assert [x["data"]["text"] for x in written(m, "entry")] == ["go", "It goes on."]


def test_a_word_about_writing_that_cannot_be_kept_costs_only_itself(m, monkeypatch):
    begins(m)
    monkeypatch.setattr(m, "_touch", lambda *_: 1 / 0)
    writes(m, 5)
    monkeypatch.undo()
    chunk(m, "It goes on.")
    assert m.prompt["text"]["text"] == "It goes on."


def test_whose_run_is_not_known_is_not_said_of_the_turn_that_is_there(m):
    """A run of omp's own is at work, the operator's message waits: the wrong
    turn would say that it writes."""
    waits = m.turn_started("go")
    writes(m, 5, run="r2")
    assert now_written(m) is None
    report(m, "custom", "h1", "r2", custom="async-result", text="done")
    writes(m, 6, run="r2")
    assert now_written(m) is None and now_written(m, "own")["chars"] == 6
    report(m, "user", "u1", "r3", text="go")
    writes(m, 7, "c9", run="r3")
    assert now_written(m)["key"] == f"tool:{waits}:c9"


def test_the_last_words_of_a_stopped_run_are_not_the_next_turns(m):
    begins(m)
    m.turn_ended("cancelled")
    m.turn_started("again")
    writes(m, 5)
    assert now_written(m) is None


def test_a_turn_that_has_answered_writes_nothing_any_more(m):
    begins(m)
    writes(m, 5)
    m.prompt_answered()
    assert now_written(m) is None
    m.reply_done()
    writes(m, 6)
    assert now_written(m) is None


@pytest.mark.parametrize("stop", ["stop", "error"])
def test_an_own_turn_that_has_replied_writes_nothing_any_more(m, stop):
    """After a failure it stays open for a while: omp can try again."""
    report(m, "custom", "h1", "r2", custom="async-result", text="done")
    report(m, "assistant", "a1", "r2", text="Seen.", stop=stop)
    assert (m.own is not None) is (stop == "error")
    writes(m, 6, run="r2")
    assert now_written(m, "own") is None


def test_a_step_that_begins_leaves_another_that_is_still_written(m):
    begins(m)
    writes(m, 4200, "c2")
    tool(m, "c1", kind="read", rawInput={"path": "a"})
    assert now_written(m)["key"][-3:] == ":c2"
    tool(m, "c2", kind="edit", rawInput={"path": "b"})
    assert now_written(m) is None


@pytest.mark.parametrize("by", ["the message is complete", "omp asks the model again"])
def test_a_step_that_broke_off_is_not_written_for_ever(m, by):
    """What takes its place can be a step that is written in no time."""
    begins(m)
    writes(m, 4200, "c2")
    if by == "the message is complete":
        report(m, "assistant", "a1", text="", stop="error", calls=[])
    else:
        m.nothing_is_written()
        assert now_written(m) is None, "also in the file: it can be minutes until something else is said"
    tool(m, "c3", kind="read", rawInput={"path": "a"})
    assert now_written(m) is None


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


# ---- a question and the call that asks it --------------------------------------

COLOUR = {"id": "c", "header": "Colour", "question": "Which colour?", "options": [{"label": "Red", "description": "warm"}, {"label": "Blue"}]}
NAME = {"id": "n", "header": "Name", "question": "What is it called?", "options": []}
WHEN = {"id": "w", "question": "When?", "multi": True, "options": [{"label": "Now"}, {"label": "At night"}]}
OWN = {"type": "string", "title": "Other (type your own)"}


def _form(*questions):
    """What omp 18.14.2 makes of the questions of one call."""
    out = {}
    for i, q in enumerate(questions):
        choices = [{"const": o["label"], "title": o["label"], **({"description": o["description"]} if "description" in o else {})} for o in q["options"]]
        if choices:
            more = {"description": q["header"]} if "header" in q else {}
            out[f"q{i}"] = {"type": "array", "title": q["question"], **more, "items": {"anyOf": choices}} if q.get("multi") \
                else {"type": "string", "title": q["question"], **more, "oneOf": choices}
        out[f"q{i}__other"] = dict(OWN)
    return {"type": "object", "properties": out}


def _asks(m, *questions, message=None, form=None):
    m.question_opened("el-1", message or (questions[0]["question"] if len(questions) == 1 else f"Answer {len(questions)} questions"),
                      form or _form(*questions))


def _calls(m, *questions, call="c1"):
    m.update({"sessionId": "s", "update": {"sessionUpdate": "tool_call", "toolCallId": call, "kind": "other", "name": "ask",
                                            "title": "Asking", "status": "pending", "rawInput": {"questions": list(questions)}}})


def _opened(m):
    return [x["data"] for x in written(m, "request_opened")]


@pytest.mark.parametrize("call_first", [True, False])
def test_a_question_is_written_once_with_its_call_and_all_words(m, call_first):
    m.turn_started("go")
    (_calls if call_first else _asks)(m, COLOUR, NAME, WHEN)
    assert _opened(m) == []
    (_asks if call_first else _calls)(m, COLOUR, NAME, WHEN)
    m.question_due("el-1")
    (one,) = _opened(m)
    assert one["call"] == "c1" and one["message"] == "Answer 3 questions"
    fields = one["schema"]["properties"]
    assert fields["q1__other"] == {"type": "string", "title": "What is it called?", "description": "Name"}
    assert {k: v for k, v in fields.items() if k != "q1__other"} == \
        {k: v for k, v in _form(COLOUR, NAME, WHEN)["properties"].items() if k != "q1__other"}, "nothing that omp said is changed"


def test_a_question_without_its_call_is_written_as_it_is_and_stays_so(m):
    m.turn_started("go")
    _asks(m, COLOUR, NAME)
    assert _opened(m) == []
    m.question_due("el-1")
    m.question_due("el-1")
    _calls(m, COLOUR, NAME)
    (one,) = _opened(m)
    assert "call" not in one and one["schema"] == _form(COLOUR, NAME), "added later it would be another question"


@pytest.mark.parametrize("asked", [
    (COLOUR,), (COLOUR, WHEN), (COLOUR | {"question": "Which car?"}, NAME), (NAME, COLOUR),
    (COLOUR | {"options": [{"label": "Red"}, {"label": "Green"}]}, NAME), (COLOUR, NAME, NAME), (COLOUR, "x"), ()])
def test_another_call_gives_it_no_words(m, asked):
    m.turn_started("go")
    _asks(m, COLOUR, NAME)
    _calls(m, *asked)
    m.question_due("el-1")
    (one,) = _opened(m)
    assert "call" not in one and one["schema"] == _form(COLOUR, NAME)


def test_one_question_without_choices_is_known_by_its_words(m):
    m.turn_started("go")
    form = _form(NAME)
    _calls(m, NAME | {"question": "What is its price?"}, call="c1")
    _asks(m, NAME, form=form)
    _calls(m, NAME, call="c2")
    assert [d["call"] for d in _opened(m)] == ["c2"]
    assert form == _form(NAME), "the daemon checks the answer by it"


def test_two_calls_that_fit_are_no_answer(m):
    m.turn_started("go")
    _calls(m, COLOUR, NAME)
    _calls(m, COLOUR, NAME | {"question": "What is its price?"}, call="c2")
    _asks(m, COLOUR, NAME)
    m.question_due("el-1")
    (one,) = _opened(m)
    assert "call" not in one and one["schema"] == _form(COLOUR, NAME)


def _free(*words):
    return [{"id": w, "question": w, "options": []} for w in words]


def _fields(m):
    return {x["key"][4:]: (x["data"].get("call"), [f.get("title") for f in x["data"]["schema"]["properties"].values()])
            for x in written(m, "request_opened")}


OTHER = "Other (type your own)"


def _ask_as(m, request_id, questions):
    m.question_opened(request_id, f"Answer {len(questions)} questions", _form(*questions))


def test_a_call_asks_only_once(m):
    """The first one still waits for its answer, and looks the same."""
    m.turn_started("go")
    server, file = _free("Name of the server?", "Its port?"), _free("Which file to delete?", "Why?")
    _ask_as(m, "el-1", server)
    _calls(m, *server, call="c1")
    _ask_as(m, "el-2", file)
    assert list(_fields(m)) == ["el-1"]
    _calls(m, *file, call="c2")
    assert _fields(m) == {"el-1": ("c1", ["Name of the server?", "Its port?"]), "el-2": ("c2", ["Which file to delete?", "Why?"])}


@pytest.mark.parametrize("due", [False, True])
def test_two_that_look_alike_get_no_words(m, due):
    """Which call belongs to which, nobody can say: also when the first has
    waited its time and gone without."""
    m.turn_started("go")
    one, two = _free("A1", "A2"), _free("B1", "B2")
    _ask_as(m, "el-1", one)
    if due:
        m.question_due("el-1")
    _ask_as(m, "el-2", two)
    _calls(m, *two, call="cB")
    _calls(m, *one, call="cA")
    m.question_due("el-1")
    m.question_due("el-2")
    assert _fields(m) == {"el-1": (None, [OTHER, OTHER]), "el-2": (None, [OTHER, OTHER])}


def test_a_call_that_came_first_is_not_given_away_twice(m):
    m.turn_started("go")
    one, two = _free("A1", "A2"), _free("B1", "B2")
    _calls(m, *one, call="cA")
    _ask_as(m, "el-1", one)
    _ask_as(m, "el-2", two)
    m.question_due("el-2")
    assert _fields(m)["el-2"] == (None, [OTHER, OTHER])


def test_a_late_call_is_not_given_to_the_next_question(m):
    m.turn_started("go")
    one, two = _free("A1", "A2"), _free("B1", "B2")
    _ask_as(m, "el-1", one)
    m.question_due("el-1")
    _calls(m, *one, call="cA")
    _ask_as(m, "el-2", two)
    m.question_due("el-2")
    assert _fields(m)["el-2"] == (None, [OTHER, OTHER])


def test_a_question_outside_every_turn_ends_with_its_process(m):
    _asks(m, COLOUR)
    m.interrupt("next_start")
    m.turn_started("next")
    m.turn_ended("completed")
    assert [x["type"] for x in written(m) if x["type"].startswith("request_")] == ["request_opened", "request_closed"]


def test_a_call_that_is_over_asks_nothing(m):
    m.turn_started("go")
    _calls(m, COLOUR)
    m.update({"sessionId": "s", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed", "rawOutput": "x"}})
    _asks(m, COLOUR)
    _calls(m, COLOUR, call="c2")
    assert [d["call"] for d in _opened(m)] == ["c2"]


def test_what_is_no_ask_form_waits_for_nobody(m):
    m.turn_started("go")
    _asks(m, message="Delete it?", form={"type": "object", "properties": {"value": {"type": "boolean"}}})
    assert len(_opened(m)) == 1


@pytest.mark.parametrize("ends", [lambda m: m.request_closed("el-1", "answered", answer={"q0": "Red"}), lambda m: m.turn_ended("cancelled"),
                                  lambda m: m.interrupt("next_start")])
def test_a_question_that_ends_while_it_waits_is_written_before_its_end(m, ends):
    m.turn_started("go")
    _asks(m, COLOUR)
    ends(m)
    lines = [x["type"] for x in written(m) if x["type"] in ("request_opened", "request_closed", "turn_ended")]
    assert lines[:2] == ["request_opened", "request_closed"] and lines.count("request_opened") == 1


def test_the_recorded_question_names_its_call(scenarios, tmp_path):
    ops = scenarios["11-question-form"].ops
    journal = JournalSide(tmp_path, scenarios["11-question-form"])
    for op in ops:
        journal.apply(op)
    (one,) = [x for x in chat_journal.read_lines(journal._map.journal.path) if x["type"] == "request_opened"]
    call = next(op.payload["update"]["toolCallId"] for op in ops if op.kind == "update" and op.payload["update"].get("name") == "ask")
    assert one["data"]["call"] == call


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


def test_words_outside_a_turn_are_one_notice_not_one_per_piece(m):
    for word in ("a ", "tool ", "server ", "failed"):
        chunk(m, word)
    chunk(m, "another", wire="w2")
    m.flush_loose(2000)
    assert [x["data"]["text"] for x in written(m, "entry")] == ["a tool server failed"]
    m.now[0] += 2000
    m.flush_loose(2000)
    assert [x["data"]["code"] for x in written(m, "entry")] == ["harness_message"] * 2


def test_finished_steps_leave_the_open_file_and_come_back_after_a_restart(m):
    m.turn_started("go")
    sizes = []
    for i in range(20):
        tool(m, f"c{i}", name="bash", rawInput={"command": "x"})
        tool(m, f"c{i}", status="completed", rawOutput={"content": [{"type": "text", "text": "y" * 5000}]})
        sizes.append(m.journal.open_path.stat().st_size)
    assert sizes[-1] < 3000 and sizes[-1] < sizes[0] + 1000
    tool(m, "c20", name="bash", rawInput={})
    tool(m, "c20", status="in_progress", rawOutput={"content": [{"type": "text", "text": "so far"}]})
    again = JournalMapper(chat_journal.ChatJournal(m.journal.path.parent, "s1"), open_interval_ms=0)
    again.restore()
    assert len(again.prompt["tools"]) == 21
    assert again.prompt["tools"]["c3"]["data"]["status"] == "done"
    assert again.prompt["tools"]["c20"]["data"]["result"] == "so far"


def test_the_reading_rules_put_lines_in_the_order_of_the_chat(m):
    m.turn_started("go")
    chunk(m, "I think", kind="agent_thought_chunk")
    m.permission_opened({"toolCall": {"toolCallId": "c1", "title": "ls"}, "options": []}, auto=False)
    tool(m, name="bash", title="ls", rawInput={})
    m.turn_ended("completed")
    order = [x["type"] + (":" + x["message"]["content"][0]["type"] if x["type"] == "message"
             and x["message"]["content"] else "") for x in as_transcript(written(m))]
    assert order.index("message:thinking") < order.index("custom_message") < order.index("message:toolCall")


def ways(m):
    """turn -> (trigger, how it ended, what the assistant said in it)"""
    out = {}
    for x in written(m):
        if x["type"] == "turn_started":
            out[x["turn"]] = [x["trigger"], None, []]
        elif x["type"] == "turn_ended":
            out[x["turn"]][1] = x["reason"]
        elif x["type"] == "entry" and x["data"].get("role") == "assistant":
            out[x["turn"]][2].append(x["data"]["text"])
    return list(out.values())


def test_every_further_cause_in_a_run_is_a_turn_of_its_own(m):
    """omp appends the reply on the second helper to the same run."""
    for n in (1, 2, 3):
        report(m, "custom", f"n{n}", custom="async-result", text=f"helper {n} is done", details={
            "jobs": [{"jobId": f"H{n}", "agentId": f"H{n}", "type": "task", "status": "completed", "durationMs": n}]})
        report(m, "assistant", f"a{n}", text=f"reply {n}", stop="stop")
    assert ways(m) == [["harness", "completed", [f"reply {n}"]] for n in (1, 2, 3)]
    assert [x["cause"]["text"] for x in written(m, "turn_started")] == [f"helper {n} is done" for n in (1, 2, 3)]
    assert [(x["id"], x["status"], x["duration_ms"]) for x in written(m, "helper")] == [
        ("H1", "done", 1), ("H2", "done", 2), ("H3", "done", 3)]


def test_a_try_again_of_its_own_turn_does_not_become_the_operators(m):
    report(m, "custom", "n1", custom="async-result", text="done")
    report(m, "assistant", "a1", stop="error", error="502")
    m.turn_started("mine")
    report(m, "assistant", "a2", run="r2", text="about the helper", stop="stop")
    m.turn_ended("error", code="rpc_error")
    assert ways(m) == [["harness", "completed", ["about the helper"]], ["message", "error", []]]


def test_its_own_run_reported_after_our_prompt_went_out_stays_its_own(m):
    m.turn_started("mine")
    report(m, "custom", "n1", custom="async-result", text="done")
    report(m, "assistant", "a1", text="about the helper", stop="stop")
    report(m, "user", "u1", run="r2")
    chunk(m, "about yours")
    report(m, "assistant", "a2", run="r2", text="about yours", stop="stop")
    m.turn_ended("completed")
    assert ways(m) == [["message", "completed", ["about yours"]], ["harness", "completed", ["about the helper"]]]


def test_the_operators_message_never_begins_a_turn_of_the_harness(m):
    m.turn_started("mine", message_id="m1")
    chunk(m, "hi")
    m.prompt_answered()
    m.turn_ended("completed")
    report(m, "user", "u1")  # all reports of the turn are late
    report(m, "assistant", "a1", text="hi", stop="stop")
    assert len(written(m, "turn_started")) == 1
    assert [x["keys"] for x in written(m, "ref")] == [["msg:m1"], [written(m, "entry")[-1]["key"]]]
    report(m, "user", "u2", run="r2", text="typed somewhere else")
    last = written(m, "entry")[-1]
    assert (last["turn"], last["data"]["text"], last["data"]["origin"]) == (None, "typed somewhere else", None)
    assert len(written(m, "turn_started")) == 1


@pytest.mark.parametrize("when", ["open", "ended"])
def test_words_only_a_report_has_are_written_from_it(m, when):
    m.turn_started("go")
    report(m, "user", "u1")
    if when == "ended":
        m.turn_ended("completed")
    report(m, "assistant", "a1", text="never on the wire", calls=[{"id": "c9", "name": "bash", "input": {}}])
    report(m, "toolResult", "t1", call="c9", tool="bash", text="out of nowhere")
    if when == "open":
        m.turn_ended("completed")
    texts = [x["data"].get("text") or x["data"].get("result") for x in written(m, "entry")]
    assert "never on the wire" in texts and "out of nowhere" in texts
    assert not [x for x in written(m, "ref") if not x["keys"]]


def test_a_message_the_wire_broke_off_gets_the_whole_text_under_its_key(m):
    m.turn_started("go")
    report(m, "user", "u1")
    chunk(m, "one two")
    report(m, "assistant", "a1", text="one two three four", stop="aborted")
    m.turn_ended("cancelled")
    said = [x for x in written(m, "entry") if x["data"].get("role") == "assistant"]
    assert len({x["key"] for x in said}) == 1
    assert (said[-1]["data"]["text"], said[-1]["native_ref"]) == ("one two three four", "a1")


def test_a_very_long_reply_keeps_its_native_id(m):
    text = "word " * 40_000
    m.turn_started("go")
    report(m, "user", "u1")
    chunk(m, text)
    report(m, "assistant", "a1", text=text[:acp_journal_mapper.REPORT_CHARS], chars=len(text))
    m.turn_ended("completed")
    entry, = [x for x in written(m, "entry") if x["data"].get("role") == "assistant"]
    assert entry["native_ref"] == "a1" and entry["data"]["chars"] == len(text)
    assert written(m, "ref")[-1]["keys"] == [entry["key"]]


def test_what_a_tool_says_about_itself(m):
    m.turn_started("go")
    tool(m, name="mcp__x__find", kind="search", title="find", rawInput={})
    tool(m, status="failed", rawOutput={"content": [], "details": {
        "exitCode": 3, "matchCount": 6, "fileCount": 2, "files": ["a", "b"], "huge": ["x" * 3000] * 300,
        "progress": []}})
    data = written(m, "entry")[-1]["data"]
    assert (data["kind"], data["exit_code"], data["found"]) == ("search", 3, {"matches": 6, "files": 2})
    assert data["details"]["files"] == ["a", "b"] and data["details_cut"] is True
    assert len(json.dumps(data["details"])) <= acp_journal_mapper.MAX_DETAILS_CHARS
    tool(m, "c2", name="bash", rawInput={})
    tool(m, "c2", status="completed", rawOutput={"content": [], "details": {"wallTimeMs": 2}})
    data = written(m, "entry")[-1]["data"]
    assert "exit_code" not in data and data["kind"] == "other" and data["details"] == {"wallTimeMs": 2}


def test_a_message_of_its_own_turn_stands_where_it_began(m):
    now = m.now[0]
    report(m, "custom", "n1", custom="async-result", text="done", at=now)
    m.now[0] += 60_000
    report(m, "assistant", "a1", text="slowly", thought="hm", at=now + 50, stop="stop")
    places = [x["ts"] for x in written(m) if x["type"] in ("turn_started", "entry")]
    assert places == [chat_journal.iso(now), chat_journal.iso(now + 50), chat_journal.iso(now + 51)]
    assert written(m, "turn_ended")[0]["ts"] == chat_journal.iso(now + 60_000)


def test_an_error_line_of_omp_shows_no_path_and_no_raw_request(m):
    said = "400 It says no. (type=x)\nraw-http-request=/tmp/box/logs/17.json"
    m.turn_started("go")
    report(m, "user", "u1", text="go")
    chunk(m, said)
    m.write_open()
    assert m.journal.read_open()["prompt"]["text"]["text"] == "400 It says no.", "not even while it is being written"
    report(m, "assistant", "a1", stop="error", error=said)
    m.reply_done((said,))
    m.turn_ended("error")
    report(m, "custom", "n1", run="r2", custom="async-result", text="done")
    report(m, "assistant", "a2", run="r2", stop="error", error=said)
    m.now[0] += acp_journal_mapper.OWN_RETRY_MS + 1
    m.settle_own()
    assert [x["data"]["text"] for x in written(m, "entry") if x["kind"] == "error"] == ["400 It says no."]
    assert [x["error"] for x in written(m, "ref") if "error" in x] == ["400 It says no."] * 2
    assert "raw-http" not in json.dumps(written(m)) and "/tmp/box" not in json.dumps(written(m))


def test_a_compaction_is_a_line_of_its_own(m):
    m.turn_started("go")
    m.report({"type": "compaction", "session": "s1", "id": "k1", "parent": "a1", "at": m.now[0] + 5,
              "first_kept": "a0", "tokens_before": 900, "tokens_after": 90, "method": "x", "summary": "short"})
    m.report({"type": "compaction", "session": "sub", "id": "k2", "at": m.now[0]})
    line, = written(m, "compaction")
    assert (line["key"], line["first_kept"], line["tokens_before"], line["tokens_after"], line["text"]) == (
        "compaction:k1", "a0", 900, 90, "short")


def test_a_rule_that_answers_is_no_request(m):
    m.turn_started("go")
    assert m.permission_opened({"toolCall": {"toolCallId": "c1"}}, auto=True) is None
    m.request_closed(None, "answered", answer="allow_always")
    assert written(m, "request_opened") == written(m, "request_closed") == []


# ---- the closed lists of the format --------------------------------------------------


def listed(where: str) -> set:
    row = next(x for x in SPEC.read_text(encoding="utf-8").splitlines() if x.startswith(f"| `{where}` |"))
    return set(re.findall(r"`([a-z_]+)`", re.sub(r"\([^)]*\)", "", row.split("|")[2]))) - {"null"}


def used_in_code(callees: dict, constants: dict) -> set:
    """String values at a position (or keyword) of the calls named."""
    found = set()
    for name in ("acp_chat.py", "acp_chat_pool.py", "acp_chat_journal.py", "acp_journal_mapper.py", "chat_journal.py"):
        for node in ast.walk(ast.parse((HERE.parent / name).read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or getattr(getattr(node.func, "value", None), "id", "") in (
                    "logger", "parser"):
                continue
            callee = getattr(node.func, "attr", getattr(node.func, "id", None))
            args = list(node.args)
            if callee == "_journal_do" and args and isinstance(args[0], ast.Constant):
                callee, args = args[0].value, args[1:]
            for where in callees.get(callee, ()):
                value = next((k.value for k in node.keywords if k.arg == where), None) if isinstance(where, str) \
                    else args[where] if where < len(args) else None
                for part in [value.body, value.orelse] if isinstance(value, ast.IfExp) else [value]:
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        found.add(part.value)
                    elif isinstance(part, (ast.Name, ast.Attribute)):
                        key = getattr(part, "id", getattr(part, "attr", None))
                        found |= {constants[key]} if key in constants else set()
    return found


def test_the_format_lists_every_code_the_daemon_can_write():
    import acp_chat
    import acp_chat_pool
    import acp_model

    names = {k: v for mod in (acp_chat, acp_chat_pool, acp_model, acp_journal_mapper)
             for k, v in vars(mod).items() if k.isupper() and isinstance(v, str)}
    errors = used_in_code({"_emit_error": (0,), "error": (0,)}, names) | {
        # what `_classify_turn` and the clock of a turn of its own add
        "empty_turn", "model_unreachable", "provider_error", "rpc_error", "harness_error"}
    assert errors == listed("error.code")
    notices = used_in_code({"_emit_notice": (0,), "notice": (0,)}, names) | {
        "background_result", "tool_result", "harness_message", "file_mention"}
    assert notices == listed("notice.code")
    assert used_in_code({"turn_ended": (0,), "interrupt_own": ()}, names) <= listed("turn_ended.reason")
    codes = used_in_code({"turn_ended": ("code",), "_finish_own": ("code",), "interrupt_own": (0,),
                          "_own_is_over": (0,), "interrupt": (1,)}, names) | {
        "restarted", "stop_incomplete", "empty_turn", "model_unreachable", "provider_error", "rpc_error",
        "process_exit", "mode_not_set"}
    assert codes == listed("turn_ended.code")
    assert used_in_code({"request_closed": ("reason",)}, names) - {"turn_ended"} <= listed("request_closed.reason")
    assert used_in_code({"_open_journal": (0,)}, names) <= listed("opened.via")
    assert used_in_code({"native_ids_missing": (0,)}, names) == listed("state.native_ids_reason")
    assert {"not_written", "changed_outside", "error"} == listed("gap.reason")


def test_a_new_cause_after_a_failure_is_a_new_turn_too(m):
    report(m, "custom", "n1", custom="async-result", text="helper 1 is done")
    report(m, "assistant", "a1", stop="error", error="502")
    report(m, "custom", "n2", custom="async-result", text="helper 2 is done")
    report(m, "assistant", "a2", text="on the second", stop="stop")
    assert ways(m) == [["harness", "error", []], ["harness", "completed", ["on the second"]]]


def test_more_words_than_the_ended_turn_had_are_not_lost(m):
    m.turn_started("go")
    report(m, "user", "u1")
    chunk(m, "one two")
    m.turn_ended("cancelled")
    report(m, "assistant", "a1", text="one two three four", stop="aborted")
    last = written(m, "entry")[-1]
    assert (last["turn"], last["data"]["text"], last["native_ref"]) == (None, "one two three four", "a1")
    assert len(written(m, "turn_started")) == 1


# ---- helpers: the open ones are always known from the journal alone ----------


def open_helpers(lines):
    """The rule of the spec, "Helpers": the newest word about each counts."""
    word = {}
    for line in lines:
        if line["type"] == "entry":
            word.update({h["id"]: h["status"] for h in (line["data"] or {}).get("helpers") or []})
        elif line["type"] == "helper":
            word[line["id"]] = line["status"]
    return sorted(name for name, status in word.items() if status == "running")


def helpers_over_time(lines):
    seen = []
    for n in range(1, len(lines) + 1):
        now = open_helpers(lines[:n])
        if not seen or seen[-1] != now:
            seen.append(now)
    return seen


@pytest.mark.parametrize("name, course", [
    ("27-wake-up-after-the-reply", [[], ["LateHelper"], []]),
    ("29-two-helpers-one-after-the-other", [[], ["HelpOne", "HelpTwo"], ["HelpTwo"], []]),
    # Two that end together come in ONE cause, and each has its line.
    ("33-four-helpers-two-end-together", [
        [], ["HelpA", "HelpB", "HelpC", "HelpD"], ["HelpB", "HelpC", "HelpD"], ["HelpC", "HelpD"], ["HelpD"], []]),
    # omp ends the outer one only after the inner one: it stands for both.
    ("34-helper-of-a-helper", [[], ["OuterOne"], []]),
    # One that had ended gets a message and works again.
    ("35-helper-woken-again", [[], ["LateHelper"], [], ["LateHelper"], []]),
])
def test_the_open_helpers_of_a_recording(scenarios, name, course, tmp_path):
    _, lines = lines_of(scenarios[name], scenarios[name].ops, tmp_path)
    assert helpers_over_time(lines) == course
    for k in range(0, len(scenarios[name].ops), 7):
        plan = [*scenarios[name].ops[:k], Restart("x"), *scenarios[name].ops[k:]]
        _, lines = lines_of(scenarios[name], plan, tmp_path / str(k))
        assert open_helpers(lines) == [], k


def start_helper(m, name="Sub", end_turn=True):
    m.turn_started("go")
    m.update({"update": {"sessionUpdate": "tool_call", "toolCallId": f"c-{name}", "title": "task", "kind": "other"}})
    m.update({"update": {"sessionUpdate": "tool_call_update", "toolCallId": f"c-{name}", "status": "in_progress",
                         "rawOutput": {"details": {"progress": [{"id": name, "status": "pending"}]}}}})
    m.update({"update": {"sessionUpdate": "tool_call_update", "toolCallId": f"c-{name}", "status": "completed",
                         "rawOutput": {"details": {"progress": [{"id": name, "status": "running"}]}}}})
    if end_turn:
        m.turn_ended("completed")


def test_a_helper_that_works_on_after_the_reply_says_that_it_lives(m):
    m.alive()
    assert written(m, "alive") == []  # a quiet chat writes nothing
    start_helper(m, end_turn=False)
    m.alive()
    m.turn_ended("completed")
    m.alive()
    assert [(a["turn"] is None, a.get("helpers")) for a in written(m, "alive")] == [(False, None), (True, ["Sub"])]


def test_stop_ends_the_helpers_with_a_line_each_and_says_what_became_of_it(m):
    start_helper(m)
    m.stop_begins()
    m.stop_settled(True, "jobs")
    assert [(x["type"], x.get("status"), x.get("confirmed"), x["turn"]) for x in written(m)[-2:]] == [
        ("helper", "stopped", None, None), ("stopped", None, True, None)]
    assert open_helpers(written(m)) == []


def test_a_stop_that_is_not_confirmed_leaves_the_helper_open(m):
    start_helper(m)
    m.stop_begins()
    m.stop_settled(False, "process")
    assert (written(m)[-1]["type"], written(m)[-1]["confirmed"]) == ("stopped", False)
    assert open_helpers(written(m)) == ["Sub"]


def test_a_stop_nobody_can_check_says_so(m):
    m.turn_started("go")
    m.stop_begins()
    m.turn_ended("cancelled")
    m.stop_settled(None)
    turn = written(m, "turn_started")[0]["turn"]
    assert [(x["confirmed"], x["turn"]) for x in written(m, "stopped")] == [(None, turn)]


def test_every_stop_has_one_line_and_nothing_else_has_one(m):
    m.turn_started("go")
    m.turn_ended("completed")
    m.stop_settled(True)  # the daemon says it after every job
    assert written(m, "stopped") == []


def test_the_next_start_says_that_the_helpers_are_gone(m):
    """After the reply no turn is open; the helper alone keeps the open state,
    so the next daemon looks at this journal at all."""
    start_helper(m)
    folder = m.journal.path.parent
    assert m.journal.open_path.exists()
    m.journal.close()
    assert chat_journal.left_open_sessions(folder) == [m.journal.session_id]
    after = JournalMapper(chat_journal.ChatJournal(folder, m.journal.session_id, clock=lambda: m.now[0]))
    after.restore()
    after.interrupt("next_start")
    line = written(after)[-1]
    assert (line["type"], line["id"], line["status"], line["step"]) == (
        "helper", "Sub", "interrupted", written(m, "entry")[-1]["key"])
    assert not after.journal.open_path.exists()


def test_a_late_word_of_the_step_does_not_open_a_helper_again(m):
    """The step is written once more at the turn's end; the helper's own line
    came before that."""
    start_helper(m, end_turn=False)
    m._helper_jobs(m.prompt, [{"type": "task", "agentId": "Sub", "status": "completed"}], None)
    m.update({"update": {"sessionUpdate": "tool_call_update", "toolCallId": "c-Sub", "status": "in_progress",
                         "rawOutput": {"details": {"progress": [{"id": "Sub", "status": "running"}]}}}})
    m.turn_ended("completed")
    assert open_helpers(written(m)) == []


def test_the_words_for_a_helper_are_the_ones_of_the_spec(m):
    for word, want in (("pending", "running"), ("running", "running"), ("completed", "done"), ("failed", "failed"),
                       ("aborted", "stopped"), ("something new", "running"), (None, "running")):
        assert acp_journal_mapper._helpers(
            {"rawOutput": {"details": {"progress": [{"id": "a", "status": word}]}}}) == [{"id": "a", "status": want}]


def test_the_last_line_of_the_step_knows_that_its_helper_has_ended(m):
    """Nothing more comes on the wire for the step; it is written at the
    turn's end from what was known, behind the helper's own line."""
    start_helper(m, end_turn=False)
    m.update({"update": {"sessionUpdate": "tool_call_update", "toolCallId": "c-Sub", "status": "in_progress"}})
    m._helper_jobs(m.prompt, [{"type": "task", "agentId": "Sub", "status": "completed"}], None)
    m.turn_ended("completed")
    step = [x for x in written(m, "entry") if x["kind"] == "tool"][-1]["data"]
    assert (step["status"], step["helpers"][0]["status"]) == ("unfinished", "done")
    assert open_helpers(written(m)) == []


def test_a_helper_that_ended_before_a_restart_is_not_ended_again(m):
    start_helper(m)
    m._helper_jobs(None, [{"type": "task", "agentId": "Sub", "status": "completed"}], None)
    after = JournalMapper(chat_journal.ChatJournal(m.journal.path.parent, "s1", clock=lambda: m.now[0]))
    after.restore()
    after.interrupt("next_start")
    assert [x["status"] for x in written(after, "helper")] == ["done"]


def test_without_the_extension_nobody_claims_that_a_helper_still_works(m):
    """Its end after the reply would come from the extension only."""
    m.native_ids_missing("not_loaded")
    start_helper(m)
    m.alive()
    assert written(m, "alive") == [] and open_helpers(written(m)) == ["Sub"]


def test_a_helper_without_a_name_is_none():
    rows = [{"status": "running"}, {"id": "", "status": "running"}, {"id": 7, "status": "running"}, {"id": "a"}]
    assert acp_journal_mapper._helpers({"rawOutput": {"details": {"progress": rows}}}) == [
        {"id": "a", "status": "running"}]
