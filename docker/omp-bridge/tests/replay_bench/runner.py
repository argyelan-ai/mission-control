"""Run plans through sides and compare. One place, so the CLI and the tests
use exactly the same loop."""
from __future__ import annotations

import random
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from . import chaos
from .compare import diff_views, explain
from .model import (Difference, KnownDifference, Op, PlanItem, ReaderView, Restart,
                    Scenario, SideFactory)


def run_plan(factory: SideFactory, scenario: Scenario, plan: list[PlanItem]) -> ReaderView:
    with tempfile.TemporaryDirectory(prefix="replay-bench-") as tmp:
        side = factory(Path(tmp), scenario)
        try:
            for item in plan:
                if isinstance(item, Restart):
                    side.restart()
                else:
                    side.apply(item)
            return side.view()
        finally:
            side.close()


def plans_for(scenario: Scenario, seeds: Iterable[int], *, repeats: int = 3,
              late: int = 2) -> Iterable[tuple[str, list[PlanItem]]]:
    """The whole set of cases for one recording."""
    ops = scenario.ops
    yield "clean", chaos.clean_plan(ops)
    if ops and ops[-1].kind == "turn_end":
        yield "open-turn", chaos.clean_plan(ops[:-1])  # the turn has not ended yet
    yield from chaos.cut_restart_plans(ops)
    yield "done-first", chaos.done_first_plan(ops)
    for seed in seeds:
        yield f"repeat seed={seed}", chaos.repeat_plan(ops, random.Random(seed), repeats)
        yield f"late-running seed={seed}", chaos.late_running_plan(ops, random.Random(seed), late)
        yield f"mix seed={seed}", chaos.random_plan(ops, random.Random(seed))


@dataclass
class CaseResult:
    recording: str
    case: str
    differences: list[Difference]
    unexplained: list[Difference]


@dataclass
class BenchReport:
    cases: list[CaseResult] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def unexplained(self) -> list[CaseResult]:
        return [c for c in self.cases if c.unexplained]

    def summary(self) -> str:
        bad = self.unexplained
        lines = [f"{len(self.cases)} cases, {sum(len(c.differences) for c in self.cases)} "
                 f"differences, {sum(len(c.unexplained) for c in bad)} unexplained "
                 f"in {len(bad)} cases, {self.seconds:.1f} s"]
        for c in bad[:20]:
            lines.append(f"  {c.recording} [{c.case}]")
            for d in c.unexplained[:3]:
                lines.append(f"      {d.signature}: {d.detail}")
        return "\n".join(lines)


def bench(
    side_a: SideFactory, side_b: SideFactory, scenarios: Iterable[Scenario],
    known: Iterable[KnownDifference] = (), seeds: Iterable[int] = range(10),
) -> BenchReport:
    """Every case of every recording through both sides; the same plan goes to
    both, the views are compared, differences are explained or not."""
    report = BenchReport()
    started = time.monotonic()
    known = list(known)
    seeds = list(seeds)
    for sc in scenarios:
        for label, plan in plans_for(sc, seeds):
            diffs = diff_views(run_plan(side_a, sc, plan), run_plan(side_b, sc, plan))
            _, unexplained = explain(diffs, sc.name, known, label)
            report.cases.append(CaseResult(sc.name, label, diffs, unexplained))
    report.seconds = time.monotonic() - started
    return report


def vanished(report: BenchReport, known: Iterable[KnownDifference]) -> list[str]:
    """Explained differences of a recording that its undisturbed run does not show. One
    that vanishes means that a side changed: either the old one was repaired
    or the new one fell back into the old mistake."""
    seen = {(c.recording, d.signature) for c in report.cases if c.case == "clean"
            for d in c.differences}
    played = {c.recording for c in report.cases}
    by_reason: dict[tuple[str, str], list[bool]] = {}
    for k in known:
        for name in played & set(k.recordings or ()):
            by_reason.setdefault((name, k.reason), []).append((name, k.signature) in seen)
    return [f"{name}: {reason}" for (name, reason), hits in sorted(by_reason.items()) if not any(hits)]


def self_check(factory: SideFactory, scenario: Scenario, seeds: Iterable[int] = range(5)) -> list[str]:
    """What a side promises about ITSELF, checked on one recording. Returns
    the broken promises as readable lines (empty = all kept). A promise a side
    does not make is not checked."""
    from .expected import last_state_violations, lost_texts
    probe = factory(Path(tempfile.mkdtemp(prefix="replay-bench-claims-")), scenario)
    claims = probe.claims
    probe.close()
    problems: list[str] = []
    clean = run_plan(factory, scenario, chaos.clean_plan(scenario.ops))
    for label, plan in plans_for(scenario, seeds):
        view = run_plan(factory, scenario, plan)
        if "keeps_every_text" in claims and not label.startswith(("repeat", "mix")):
            with tempfile.TemporaryDirectory(prefix="replay-bench-") as tmp:
                side = factory(Path(tmp), scenario)
                for item in plan:
                    side.restart() if isinstance(item, Restart) else side.apply(item)
                # What waits for the end of an open turn is in the open state.
                side.end()
                for text in lost_texts([i for i in plan if isinstance(i, Op)], side.lines()):
                    problems.append(f"{scenario.name} [{label}] lost: {text}")
        if "survives_restart" in claims and label.startswith("restart@") or \
                "dedups" in claims and label.startswith("repeat"):
            for d in diff_views(clean, view):
                problems.append(f"{scenario.name} [{label}] differs from its own clean run: "
                                f"{d.signature}: {d.detail}")
        if "last_state_counts" in claims:
            ops = [i for i in plan if isinstance(i, Op)]
            for line in last_state_violations(view.entries, ops):
                problems.append(f"{scenario.name} [{label}] last state: {line}")
    return problems
