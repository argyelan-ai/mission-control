"""Deliberately wrong sides. They exist to prove the comparison bites: each
one is today's side with ONE flaw, and the bench must report it.

If a flaw here stops being detected, the comparison has gone blind — that is
what tests/test_replay_bench.py guards.
"""
from __future__ import annotations

from pathlib import Path

from .model import Op, ReaderView, Scenario
from .sink_side import TodaySide


class _Wrong(TodaySide):
    flaw = "base"

    @property
    def name(self) -> str:  # type: ignore[override]
        return f"wrong:{self.flaw}"


class DropsLastReply(_Wrong):
    """Loses the final assistant text of the chat."""
    flaw = "drops-last-reply"

    def view(self) -> ReaderView:
        v = super().view()
        for i in range(len(v.entries) - 1, -1, -1):
            e = v.entries[i]
            if e.get("kind") == "message" and e.get("role") == "assistant" and e.get("text"):
                return ReaderView(v.entries[:i] + v.entries[i + 1:], v.turn_state)
        return v


class ForgetsOnRestart(_Wrong):
    """A restart wipes what was written before it."""
    flaw = "forgets-on-restart"

    def restart(self) -> None:
        if self._path is not None:
            self._path.write_text("", encoding="utf-8")
        super().restart()


class StuckWorking(_Wrong):
    """Never leaves the working state."""
    flaw = "stuck-working"

    def view(self) -> ReaderView:
        return ReaderView(super().view().entries, "working")


class SwapsAdjacent(_Wrong):
    """Two neighbouring steps in the wrong order."""
    flaw = "swaps-adjacent"

    def view(self) -> ReaderView:
        v = super().view()
        e = list(v.entries)
        if len(e) >= 2:
            e[0], e[1] = e[1], e[0]
        return ReaderView(e, v.turn_state)


class FirstWriteWins(_Wrong):
    """Ignores a repeated op id as well as everything of the later turns of
    the same recording — i.e. a de-duplication that is too greedy: it also
    drops different lines that merely look alike (same update kind + tool id)."""
    flaw = "greedy-dedup"

    def __init__(self, workdir: Path, scenario: Scenario):
        super().__init__(workdir, scenario)
        self._seen: set[tuple] = set()

    def apply(self, op: Op) -> None:
        update = op.payload.get("update") or {}
        key = (op.kind, update.get("sessionUpdate"), update.get("toolCallId"), update.get("status"))
        if op.kind == "update" and update.get("toolCallId"):
            if key in self._seen:
                return
            self._seen.add(key)
        super().apply(op)


ALL_WRONG_SIDES = (DropsLastReply, ForgetsOnRestart, StuckWorking, SwapsAdjacent, FirstWriteWins)


class DedupToday(TodaySide):
    """Not wrong: today's side plus the one thing it lacks for repeated lines,
    skipping an op id it has already applied. Proves the claim check can pass."""
    name = "today+dedup"
    claims = frozenset({"dedups"})

    def __init__(self, workdir: Path, scenario: Scenario):
        super().__init__(workdir, scenario)
        self._applied: set[str] = set()

    def apply(self, op: Op) -> None:
        if op.op_id in self._applied:
            return
        self._applied.add(op.op_id)
        super().apply(op)

    def restart(self) -> None:
        super().restart()
        self._applied = set()  # this stand-in keeps no state across a restart
