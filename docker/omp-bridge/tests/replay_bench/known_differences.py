"""Differences between two sides that were looked at and explained.

Today's sink against the chat journal (etappe 1, gate point 1). Every entry
says what is different and why the old side is the wrong one, or why the
journal's rule was decided (ADR-117). A wildcard never goes in here: an entry
names the exact difference, and either the recordings or the kind of
interruption it belongs to.

The entries for interruptions are wide, because today's sink loses or doubles
almost everything there. What the journal itself does under an interruption is
therefore not judged by them but by its own promise
(tests/test_acp_journal_mapper.py): after a restart at ANY line the picture
is that of the undisturbed run, and a repeated line that is no text adds
nothing.
"""
from __future__ import annotations

from typing import Iterable, Optional

from .model import KnownDifference


def _all(signatures: Iterable[str], reason: str, *, recordings: Optional[tuple] = None,
         cases: Optional[tuple] = None) -> list[KnownDifference]:
    return [KnownDifference(s, reason, recordings, cases) for s in signatures]


_KEPT = ("message:extra", "message:text", "thinking:extra", "thinking:text", "tool:extra",
         "tool:missing", "tool:diffs", "tool:result", "tool:stats", "tool:status", "turn_state",
         "usage:extra", "usage:components", "usage:contextWindow",
         "usage:inputTokens", "usage:source", "usage:usedPct", "usage:sessionCost")
_DOUBLED = ("message:missing", "tool:missing", "tool:extra", "tool:result", "tool:status", "tool:diffs",
            "tool:stats", "thinking:text", "usage:missing", "elicitation:missing",
            "elicitation_result:missing", )

KNOWN_DIFFERENCES: list[KnownDifference] = [
    *_all(("tool:name", "tool:title"),
          "omp's own tool name is on the wire; the old mapper guesses it from the ACP kind and "
          "calls `write` \"edit\" and `glob` \"grep\"",
          recordings=("03-approval-write-as-form", "31-what-tools-say-about-themselves")),
    *_all(("thinking:extra", "thinking:missing"),
          "the model thought before it asked; the old sink writes a thought when it ends, so it "
          "stands behind the question asked meanwhile",
          recordings=("02-permission-bash-native", "04-permission-stop-while-open", "08-live-output",
                      "21-model-gone-in-turn", "22-daemon-restart-in-turn")),
    *_all(("message:extra", "message:missing", "message:text"),
          "a request never outlives its turn (ADR-117 §3.7): the journal closes it as expired, and "
          "a late yes, which runs nothing, is no answer any more; the old sink leaves it open or "
          "shows the late yes",
          recordings=("04-permission-stop-while-open", "acp-permission-tool",
                      "acp-tool-live-diff-cost-18.10.1")),
    *_all(("tool:result", "tool:status"),
          "a step without an end of its own is over when its turn is (stopped, or the daemon was "
          "killed); the old sink shows it at work for ever",
          recordings=("04-permission-stop-while-open", "22-daemon-restart-in-turn")),
    *_all(("message:text", "message:extra"),
          "two messages of the harness (two ids on the wire); the old sink glues them into one "
          "bubble without a blank, and only one of them could carry its native id",
          recordings=("acp-long-reasoning", "21-model-gone-in-turn",
                      "30-helper-ends-during-the-reply")),
    *_all(("usage:extra", "usage:missing", "turn_state"),
          "a second prompt inside a turn (the daemon never sends one): its message belongs behind "
          "the end of the turn it cut off, and the chat works until the second one has ended",
          recordings=("06-context-during-turn-cancels",)),
    *_all(("tool:result", "tool:status"),
          "the last state of a step counts: the sub-agent said \"completed\" at its start and worked "
          "on; the old sink keeps the first \"done\"",
          recordings=("10-subagent", "26-stop-with-nested-subagent", "27-wake-up-after-the-reply",
                      "29-two-helpers-one-after-the-other", "33-four-helpers-two-end-together",
                      "34-helper-of-a-helper", "35-helper-woken-again")),
    *_all(("tool:extra", "tool:missing"),
          "omp asks before it says which call asks; the journal's question waits for the call, so the "
          "step stands before its question and the question can name it",
          recordings=("11-question-form",)),
    *_all(("usage:extra",),
          "a turn that ended without a text still used tokens; the old sink writes no line for it",
          recordings=("10-subagent",)),
    *_all(("tool:result", "tool:status", "tool:diffs", "tool:stats", "tool:images"),
          "the same rule with a made-up order, \"running\" behind \"done\": the step runs again",
          cases=("late-running", "done-first", "mix")),
    *_all(("message:extra",),
          "the half answer a restart cut off: the journal keeps it (marked incomplete), the old sink "
          "has only the card",
          recordings=("23-long-text-daemon-restart",)),
    *_all(("message:extra", "message:text", "thinking:extra", "tool:extra", "usage:extra",
           "usage:outputTokens"),
          "omp began a turn by itself after the reply; nothing of it is on the wire, so today's chat "
          "never shows that answer. The journal has it from the extension",
          recordings=("27-wake-up-after-the-reply", "28-wake-up-with-tool",
                      "29-two-helpers-one-after-the-other", "33-four-helpers-two-end-together",
                      "34-helper-of-a-helper", "35-helper-woken-again")),
    *_all(("message:extra",),
          "the result of a helper that ended while the reply was written: only the extension tells it",
          recordings=("30-helper-ends-during-the-reply",)),
    *_all(_KEPT, "a restart: the old sink forgets the open text, the open steps and the reading; the "
          "journal has them", cases=("restart", "mix")),
    *_all(("message:extra", "message:text"), "the open text of a turn that has not ended is only in the "
          "live view of the old sink; the journal has what a message report has completed",
          cases=("open-turn",)),
    *_all(_DOUBLED, "a line delivered twice: the old sink writes the step, the request, the message or "
          "the end of the turn a second time; the journal has one key for it", cases=("repeat", "mix")),
]
