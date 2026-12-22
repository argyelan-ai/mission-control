"""Seeded interruptions of the delivery. Each function returns a PLAN (ops and
restarts in delivery order); the recording itself is never changed.

  cut_restart_plans   a restart after EVERY line (not sampled)
  repeat_plan         some lines delivered twice in a row (same op_id)
  late_running_plan   a "running" update arriving after the step was "done"
  done_first_plan     the "done" of a step moved to the front, its "running" after it
  random_plan         a seeded mix of all of the above
A failure always names its seed; the same seed gives the same plan.
"""
from __future__ import annotations

import random
from typing import Iterator

from .expected import TERMINAL
from .model import Op, PlanItem, Restart


def clean_plan(ops: list[Op]) -> list[PlanItem]:
    return list(ops)


def cut_restart_plans(ops: list[Op]) -> Iterator[tuple[str, list[PlanItem]]]:
    for k in range(len(ops) + 1):
        yield f"restart@{k}", [*ops[:k], Restart(f"restart@{k}"), *ops[k:]]


def _status(op: Op) -> str:
    return str(((op.payload.get("update") or {}) if op.kind == "update" else {}).get("status") or "").lower()


def _tool_id(op: Op, kind: str = "tool_call_update") -> str | None:
    update = (op.payload.get("update") or {}) if op.kind == "update" else {}
    return update.get("toolCallId") if update.get("sessionUpdate") == kind else None


def repeat_plan(ops: list[Op], rng: random.Random, count: int = 3) -> list[PlanItem]:
    if not ops:
        return []
    picks = sorted(rng.sample(range(len(ops)), min(count, len(ops))))
    plan: list[PlanItem] = []
    for i, op in enumerate(ops):
        plan.append(op)
        if i in picks:
            plan.append(op)
    return plan


def _late_running_op(done_op: Op, n: int) -> Op:
    tid = _tool_id(done_op)
    return Op(f"{done_op.op_id}+late{n}", "update", {
        "sessionId": done_op.payload.get("sessionId"),
        "update": {"sessionUpdate": "tool_call_update", "toolCallId": tid, "status": "in_progress"},
    })


def late_running_plan(ops: list[Op], rng: random.Random, count: int = 2) -> list[PlanItem]:
    """After a step's "done", a "running" for the same id arrives later —
    anywhere up to and including after the turn ended."""
    done_at = [i for i, op in enumerate(ops) if _tool_id(op) and _status(op) in TERMINAL]
    plan: list[PlanItem] = list(ops)
    inserts: list[tuple[int, Op]] = []
    for n, i in enumerate(rng.sample(done_at, min(count, len(done_at)))):
        inserts.append((rng.randint(i + 1, len(ops)), _late_running_op(ops[i], n)))
    for pos, op in sorted(inserts, key=lambda t: -t[0]):
        plan.insert(pos, op)
    return plan


def done_first_plan(ops: list[Op]) -> list[PlanItem]:
    """For every step that has updates other than "done": the first "done" is
    moved right behind the step's start and everything else of the step comes
    after it — the sub-agent shape (done first, more running after)."""
    plan = list(ops)
    for tid in {t for t in (_tool_id(o, "tool_call") for o in ops) if t}:
        start = next(i for i, o in enumerate(plan) if _tool_id(o, "tool_call") == tid)
        later = [i for i, o in enumerate(plan)
                 if i > start and _tool_id(o) == tid]
        done = [i for i in later if _status(plan[i]) in TERMINAL]
        running = [i for i in later if _status(plan[i]) not in TERMINAL]
        if not done or not running or done[0] < running[0]:
            continue  # nothing to move, or it already comes first
        moved = plan.pop(done[0])
        plan.insert(start + 1, moved)
    return plan


def random_plan(ops: list[Op], rng: random.Random) -> list[PlanItem]:
    plan = late_running_plan(ops, rng, count=rng.randint(0, 2))
    out: list[PlanItem] = []
    for item in plan:
        out.append(item)
        roll = rng.random()
        if roll < 0.05:
            out.append(item)          # repeated line
        elif roll < 0.08:
            out.append(Restart("random"))
    return out
