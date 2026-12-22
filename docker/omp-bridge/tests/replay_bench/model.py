"""The interface between the bench and a chat side.

A side is "something that takes ACP-level input and lets a reader look at the
result". Today that is the chat daemon's event sink (mapper -> transcript file
-> the backend's history reader). Later it is the new journal. Both implement
`ReplaySide`; the bench never looks inside.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Union

#: Op kinds. One op = one thing that happened on the ACP wire, in the words of
#: the chat daemon (not in the words of the wire, so a side does not have to
#: know the JSON-RPC framing).
OP_KINDS = (
    "user",                # a prompt starts a turn; payload {"text": str | None}
    "update",              # session/update; payload = its params
    "permission",          # session/request_permission; payload = its params
    "permission_outcome",  # our answer; payload {"params": ..., "choice": str}
    "elicitation",         # elicitation/create; payload {"id": str, "message", "schema", "plan_approval"}
    "elicitation_result",  # our answer; payload {"id": str, "status": str, "content": dict | None}
    "turn_end",            # prompt result; payload {"stopReason": str, "usage": dict | None}
    "turn_error",          # the prompt failed; payload {"message": str}
    "cancel",              # session/cancel sent; payload {}
    "report",              # a line of the chat extension: a stored message and its entry id
    "process_gone",        # the daemon was killed; the next op is a new process's
)


@dataclass(frozen=True)
class Op:
    #: Stable id of the recorded line ("<recording>:<line>"). A re-delivered op
    #: carries the SAME op_id — that is what a side may de-duplicate on.
    op_id: str
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Restart:
    """The chat service process restarts here: everything in memory is gone,
    what was persisted stays. Delivery then goes on with the next op."""
    label: str = "restart"


PlanItem = Union[Op, Restart]


@dataclass
class Scenario:
    name: str
    ops: list[Op]
    #: toolCallId -> the tool's real name as the wire said it (what omp's own
    #: session file gives the daemon via `tool_name_resolver`).
    tool_names: dict[str, str] = field(default_factory=dict)
    #: Wire lines that carry no op (initialize, fs/*, steering, ...): kept as a
    #: count so the report can say what a recording had that the bench skips.
    skipped: dict[str, int] = field(default_factory=dict)


@dataclass
class ReaderView:
    """What a reader sees at the end: the steps in order, and whether the chat
    reads as working or idle. Times and ids that differ per run are removed."""
    entries: list[dict[str, Any]]
    turn_state: str  # "working" | "idle"


class ReplaySide(Protocol):
    """What a chat side implements."""

    name: str
    #: What the side promises. The bench checks a promise only when it is made:
    #:   "dedups"             an op delivered twice (same op_id) changes nothing
    #:   "survives_restart"   a restart anywhere leaves the same end picture
    #:   "last_state_counts"  a step's last state wins (see expected.py)
    #:   "keeps_every_text"   no text of the wire or a report is missing (see
    #:                        expected.lost_texts); the side has `end()`, which closes
    #:                        an open turn, and `lines()`
    claims: frozenset

    def apply(self, op: Op) -> None:
        """Take one op. Never raises on an op it does not care about."""

    def restart(self) -> None:
        """Lose all memory, keep what was persisted (a service restart)."""

    def view(self) -> ReaderView:
        """What a reader looks at now."""

    def close(self) -> None:
        """Release files. Safe to call twice."""


#: Builds a fresh side in an empty working directory for one scenario.
SideFactory = Callable[[Path, Scenario], ReplaySide]


@dataclass(frozen=True)
class Difference:
    #: "<entry kind>:<field>" or "<entry kind>:missing" / ":extra" / "turn_state"
    signature: str
    detail: str
    index: int = -1


@dataclass(frozen=True)
class KnownDifference:
    """A difference that was looked at and explained. Never a wildcard over
    everything: a signature and, optionally, the recordings it applies to."""
    signature: str
    reason: str
    recordings: Optional[tuple[str, ...]] = None
    #: Only in these cases (the plan's label up to "@" or a blank): "clean",
    #: "open-turn", "restart", "done-first", "repeat", "late-running", "mix".
    cases: Optional[tuple[str, ...]] = None
