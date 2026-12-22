"""Rules a side can be checked against, independent of any other side.

The last state of a step counts (measured: omp sub-agents report "done"
first, then more "running" for the same id). A step is final when its last
update is final, or at the latest when the turn ends.
"""
from __future__ import annotations

from .model import Op

TERMINAL = ("completed", "failed", "error", "cancelled")


def last_state_per_tool(ops: list[Op]) -> dict[str, str]:
    """toolCallId -> "running" | "done" | "failed", by the LAST update on the
    wire for that id, with the turn end closing what is still open ("ended").
    Only steps the wire seeded with a `tool_call` count."""
    seeded: set[str] = set()
    state: dict[str, str] = {}
    for op in ops:
        if op.kind in ("turn_end", "turn_error", "process_gone"):
            seeded.clear()  # what comes later for its steps changes nothing any more
            for tid, st in list(state.items()):
                if st == "running":
                    state[tid] = "ended"
            continue
        if op.kind != "update":
            continue
        update = op.payload.get("update") or {}
        tid = update.get("toolCallId")
        kind = update.get("sessionUpdate")
        if not tid:
            continue
        if kind == "tool_call":
            seeded.add(tid)
            state[tid] = "running"
        elif kind == "tool_call_update" and tid in seeded:
            status = str(update.get("status") or "").lower()
            if status == "completed":
                state[tid] = "done"
            elif status in ("failed", "error", "cancelled"):
                state[tid] = "failed"
            else:
                state[tid] = "running"
    return state


def reopened_tools(ops: list[Op]) -> list[str]:
    """Steps that got a non-final update AFTER a final one: where "the first
    done is final" and "the last state counts" give different pictures."""
    done: set[str] = set()
    out: list[str] = []
    for op in ops:
        update = (op.payload.get("update") or {}) if op.kind == "update" else {}
        tid = update.get("toolCallId")
        if not tid or update.get("sessionUpdate") != "tool_call_update":
            continue
        status = str(update.get("status") or "").lower()
        if status in TERMINAL:
            done.add(tid)
        elif tid in done and tid not in out:
            out.append(tid)
    return out


def view_tool_states(entries: list[dict]) -> dict[str, str]:
    """toolUseId -> the status the reader shows, for the steps of a view.
    A side must put the tool's wire id in `toolUseId` and one of
    running | done | error in `status` of every tool entry."""
    return {str(e["toolUseId"]): str(e.get("status")) for e in entries
            if e.get("kind") == "tool" and e.get("toolUseId")}


def last_state_violations(entries: list[dict], ops: list[Op]) -> list[str]:
    """Steps whose picture breaks "the last state counts": still shown as
    running although the wire's last word was final or the turn is over, or
    shown as final although the wire's last word is "running" in an open turn.
    Returns "<id>: wire <state>, reader <status>" strings."""
    wire, shown = last_state_per_tool(ops), view_tool_states(entries)
    bad = []
    for tid, want in wire.items():
        got = shown.get(tid)
        if got is None:
            continue  # a step the reader does not show at all is a different check
        if (want == "running") != (got == "running"):
            bad.append(f"{tid}: wire {want}, reader {got}")
    return bad
