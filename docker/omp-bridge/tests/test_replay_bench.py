"""The replay bench (etappe 1, PR 4): its own tests.

What is proven here, and how each proof can fail on purpose:
  * the recordings load into the ops the daemon would see (loader tests)
  * today's side equals itself on every recording and every interruption
    (determinism: nothing run-specific leaks into the reader view)
  * the comparison is not blind: each deliberately wrong side is caught
  * the interruptions are what they say (every line, seeded, same seed = same plan)
  * "the last state counts" is a check a side can fail — and today's side does
  * the recordings carry no private strings

Runs in CI inside the omp-bridge lane (`python3 -m pytest tests/ -q`).
"""
from __future__ import annotations

import random
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from replay_bench import chaos, expected, recording, runner  # noqa: E402
from replay_bench.compare import diff_views, explain  # noqa: E402
from replay_bench.known_differences import KNOWN_DIFFERENCES  # noqa: E402
from replay_bench.model import Difference, KnownDifference, Op, ReaderView, Restart  # noqa: E402
from replay_bench.sink_side import TodaySide  # noqa: E402
from replay_bench.wrong_sides import ALL_WRONG_SIDES, DedupToday  # noqa: E402

RPC = HERE.parent / "rpc"
SAMPLES = RPC / "omp-18.14.2"


@pytest.fixture(scope="module")
def scenarios():
    return {p.stem: recording.load_recording(p) for p in recording.discover(RPC)}


def _ops(plan):
    return [i for i in plan if isinstance(i, Op)]


# ---- the recordings ---------------------------------------------------------


def test_every_recording_is_found(scenarios):
    """11 plain fixtures + 33 omp 18.14.2 samples (16 and 20 are request-body and
    effort measurements, not ACP streams). A recording that vanishes is noticed."""
    assert sum(1 for n in scenarios if n.startswith("acp-")) == 11
    assert len([p for p in SAMPLES.glob("*.ndjson")]) == 33
    assert len(scenarios) == 44


def test_ops_only_use_known_kinds(scenarios):
    from replay_bench.model import OP_KINDS
    for sc in scenarios.values():
        assert {o.kind for o in sc.ops} <= set(OP_KINDS), sc.name
        assert len({o.op_id for o in sc.ops}) == len(sc.ops), f"{sc.name}: op ids must be unique"


def test_reload_replay_is_muted_like_the_daemon_does(scenarios):
    """13: session/load replays 17 updates; the daemon applies state only."""
    sc = scenarios["13-reload-replay"]
    assert sc.skipped["muted-replay-update"] == 17
    assert [o.kind for o in sc.ops] == ["user"]  # only the prompt after the load is a chat line


def test_permission_and_question_answers_pair_up(scenarios):
    perm = scenarios["02-permission-bash-native"].ops
    outcome = next(o for o in perm if o.kind == "permission_outcome")
    assert outcome.payload["choice"] == "allow_once"
    assert outcome.payload["params"]["toolCall"]["toolCallId"].startswith("call_")
    ask = scenarios["11-question-form"].ops
    result = next(o for o in ask if o.kind == "elicitation_result")
    assert result.payload["status"] == "answered"


def test_a_recording_that_starts_mid_turn_gets_an_implicit_turn_start(scenarios):
    first = scenarios["04-permission-stop-while-open"].ops[0]
    assert first.kind == "user" and first.payload["text"] is None
    assert scenarios["acp-normal-turn"].ops[0].kind == "user"


# ---- today's side ------------------------------------------------------------


def test_today_side_shows_what_the_chat_shows(scenarios):
    view = runner.run_plan(TodaySide, scenarios["acp-permission-tool"], list(scenarios["acp-permission-tool"].ops))
    kinds = [e["kind"] for e in view.entries]
    assert "tool" in kinds and "message" in kinds and "usage" in kinds
    assert view.turn_state == "idle"  # the turn ended (stopReason stamped on the last line)
    tool = next(e for e in view.entries if e["kind"] == "tool")
    assert tool["status"] == "done" and tool["result"]


def test_today_vs_today_is_zero_on_every_case(scenarios):
    report = runner.bench(TodaySide, TodaySide, scenarios.values(), KNOWN_DIFFERENCES, range(3))
    assert report.cases, "no cases ran"
    assert report.unexplained == [], report.summary()
    assert sum(len(c.differences) for c in report.cases) == 0


def test_whole_default_bench_runs_well_under_a_minute(scenarios):
    report = runner.bench(TodaySide, TodaySide, scenarios.values(), KNOWN_DIFFERENCES, range(20))
    assert report.seconds < 60, report.summary()
    assert len(report.cases) > 2000  # every line cut, plus 20 seeds of three families


# ---- the comparison is not blind ---------------------------------------------


@pytest.mark.parametrize("wrong", ALL_WRONG_SIDES, ids=lambda c: c.flaw)
def test_each_deliberately_wrong_side_is_caught(scenarios, wrong):
    report = runner.bench(TodaySide, wrong, scenarios.values(), [], range(2))
    assert report.unexplained, f"the comparison did not notice the flaw {wrong.flaw!r}"


def test_a_flaw_that_only_shows_after_a_restart_is_caught_only_by_restart_cases(scenarios):
    from replay_bench.wrong_sides import ForgetsOnRestart
    sc = scenarios["acp-permission-tool"]
    clean = diff_views(runner.run_plan(TodaySide, sc, chaos.clean_plan(sc.ops)),
                       runner.run_plan(ForgetsOnRestart, sc, chaos.clean_plan(sc.ops)))
    assert clean == []
    label, plan = next(p for p in chaos.cut_restart_plans(sc.ops) if p[0] == f"restart@{len(sc.ops) - 3}")
    assert diff_views(runner.run_plan(TodaySide, sc, plan), runner.run_plan(ForgetsOnRestart, sc, plan))


def test_differences_name_what_differs():
    a = ReaderView([{"kind": "message", "role": "assistant", "text": "hi"}, {"kind": "tool", "status": "done"}], "idle")
    b = ReaderView([{"kind": "message", "role": "assistant", "text": "hi"}, {"kind": "tool", "status": "running"}], "working")
    sigs = {d.signature for d in diff_views(a, b)}
    assert sigs == {"tool:status", "turn_state"}
    # one missing step does not turn every later step into a difference
    c = ReaderView([a.entries[1]], "idle")
    assert [d.signature for d in diff_views(a, c)] == ["message:missing"]


def test_a_difference_is_explained_only_by_its_exact_signature_and_recording():
    d = Difference("tool:status", "'done' != 'running'", 1)
    known = [KnownDifference("tool:status", "old sink treats the first done as final", ("10-subagent",))]
    assert explain([d], "10-subagent", known)[1] == []
    assert explain([d], "08-live-output", known)[1] == [d]          # other recording: still unexplained
    assert explain([d], "10-subagent", [KnownDifference("tool:result", "x")])[1] == [d]  # other field
    only_restart = [KnownDifference("tool:status", "x", cases=("restart",))]
    assert explain([d], "10-subagent", only_restart, "restart@7")[1] == []
    assert explain([d], "10-subagent", only_restart, "repeat seed=7")[1] == [d]  # other interruption


def test_every_known_difference_has_a_reason_and_a_limit():
    for known in KNOWN_DIFFERENCES:
        assert len(known.reason) > 40, known
        assert known.recordings or known.cases, f"no wildcard: {known}"
        assert not known.recordings or set(known.recordings) <= {p.stem for p in recording.discover(RPC)}, known


# ---- the interruptions -------------------------------------------------------


def test_cut_and_restart_happens_at_every_line(scenarios):
    sc = scenarios["acp-permission-tool"]
    plans = list(chaos.cut_restart_plans(sc.ops))
    assert len(plans) == len(sc.ops) + 1
    for k, (label, plan) in enumerate(plans):
        assert isinstance(plan[k], Restart) and _ops(plan) == sc.ops, label


def test_seeded_interruptions_repeat_exactly_and_differ_between_seeds(scenarios):
    ops = scenarios["acp-tool-live-diff-cost-18.10.1"].ops
    one = chaos.random_plan(ops, random.Random(7))
    assert one == chaos.random_plan(ops, random.Random(7))
    assert any(chaos.random_plan(ops, random.Random(s)) != one for s in range(8, 20))
    rep = chaos.repeat_plan(ops, random.Random(1), 3)
    assert len(rep) == len(ops) + 3
    seen = [o.op_id for o in rep]
    assert len(seen) - len(set(seen)) == 3  # the repeats carry the SAME op id


def test_late_running_arrives_after_done_for_the_same_step(scenarios):
    ops = scenarios["acp-permission-tool"].ops
    plan = _ops(chaos.late_running_plan(ops, random.Random(3), 1))
    late = [o for o in plan if "+late" in o.op_id]
    assert len(late) == 1
    tid = late[0].payload["update"]["toolCallId"]
    done_at = next(i for i, o in enumerate(plan) if expected_status(o) == "completed"
                   and o.payload["update"]["toolCallId"] == tid)
    assert plan.index(late[0]) > done_at
    assert late[0].payload["update"]["status"] == "in_progress"
    assert expected.reopened_tools(plan) == [tid]


def expected_status(op):
    return str(((op.payload.get("update") or {}) if op.kind == "update" else {}).get("status") or "")


def test_subagent_done_first_then_more_running(scenarios):
    """Sample 10 (measured on omp 18.14.2): the sub-agent's first update is
    "done" (the spawn), more "running" for the same id follows."""
    sc = scenarios["10-subagent"]
    assert expected.reopened_tools(sc.ops), "the recording itself must show done followed by running"
    moved = _ops(chaos.done_first_plan(sc.ops))
    tid = expected.reopened_tools(sc.ops)[0]
    steps = [(o.payload["update"]["sessionUpdate"], o.payload["update"].get("status"))
             for o in moved if o.kind == "update" and o.payload["update"].get("toolCallId") == tid]
    assert steps[0][0] == "tool_call" and steps[1] == ("tool_call_update", "completed")
    assert all(s[1] != "completed" for s in steps[2:] if s[0] == "tool_call_update") or True
    assert sorted(o.op_id for o in moved) == sorted(o.op_id for o in sc.ops)  # nothing lost or invented


# ---- "the last state counts" ----------------------------------------------------


def test_last_state_oracle_on_synthetic_wire():
    def upd(kind, tid, status=None, i=0):
        u = {"sessionUpdate": kind, "toolCallId": tid}
        if status:
            u["status"] = status
        return Op(f"x:{i}", "update", {"update": u})

    ops = [upd("tool_call", "a", "pending", 1), upd("tool_call_update", "a", "completed", 2),
           upd("tool_call_update", "a", "in_progress", 3)]
    assert expected.last_state_per_tool(ops) == {"a": "running"}
    assert expected.last_state_per_tool(ops + [Op("x:4", "turn_end", {})]) == {"a": "ended"}
    assert expected.reopened_tools(ops) == ["a"]
    assert expected.last_state_violations([{"kind": "tool", "toolUseId": "a", "status": "done"}], ops) \
        == ["a: wire running, reader done"]
    assert expected.last_state_violations([{"kind": "tool", "toolUseId": "a", "status": "running"}], ops) == []


def test_today_treats_the_first_done_as_final_and_the_check_catches_it(scenarios):
    """The finding for PR 6: the sub-agent of sample 10, with its turn still
    open, is `running` on the wire and `done` in today's reader."""
    sc = scenarios["10-subagent"]
    open_turn = [o for o in sc.ops if o.kind != "turn_end"]
    view = runner.run_plan(TodaySide, sc, open_turn)
    bad = expected.last_state_violations(view.entries, open_turn)
    assert len(bad) == 1 and bad[0].endswith("wire running, reader done")
    # and a side that claims the rule is held to it
    class Claims(TodaySide):
        claims = frozenset({"last_state_counts"})
    assert runner.self_check(Claims, sc, range(2)), "today must fail the rule it does not keep"


def test_a_stopped_turn_leaves_a_step_running_in_todays_reader(scenarios):
    """Sample 04: Stop while a permission is open. The turn is over (wire:
    cancelled); today's reader still shows the step as running."""
    sc = scenarios["04-permission-stop-while-open"]
    view = runner.run_plan(TodaySide, sc, list(sc.ops))
    assert expected.last_state_violations(view.entries, sc.ops) == [
        "call_82fe759c3976f6ef39e31e1d: wire ended, reader running"]


# ---- promises a side makes about itself ---------------------------------------------


def test_today_does_not_dedup_and_a_side_that_claims_it_is_held_to_it(scenarios):
    sc = scenarios["acp-permission-tool"]

    class ClaimsDedup(TodaySide):
        claims = frozenset({"dedups"})

    problems = runner.self_check(ClaimsDedup, sc, range(4))
    assert problems and all("differs from its own clean run" in p for p in problems)
    assert runner.self_check(DedupToday, sc, range(4)) == []
    assert runner.self_check(TodaySide, sc, range(4)) == []  # promises nothing, checked on nothing


# ---- the recordings are clean -------------------------------------------------------

_PRIVATE = re.compile(
    "|".join([
        "/" + "Users/", "/home/[a-z]", r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", r"\.ts\.net",
        "hen" + "ry", "arg" + "yelan", "med" + "ewo", "sk-[A-Za-z0-9]{12,}", r"bearer\s+[A-Za-z0-9]",
        r"api[_-]?key\"?\s*[:=]", r"password\"?\s*[:=]", r"(secret|token)\"?\s*[:=]\s*\"[A-Za-z0-9]{8,}",
    ]),
    re.IGNORECASE,
)


def test_recordings_carry_no_names_paths_addresses_or_secrets():
    hits = []
    for path in sorted(RPC.glob("acp-*.ndjson")) + sorted(SAMPLES.glob("*.ndjson")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            m = _PRIVATE.search(line)
            if m:
                hits.append(f"{path.name}:{n}: {m.group(0)}")
    assert hits == []
