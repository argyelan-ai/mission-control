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


def _squeezed(value) -> str:
    return "".join(str(value or "").split())


def lost_texts(ops: list[Op], lines: list[dict]) -> list[str]:
    """Texts that came on the wire or in a report of the chat's own session
    and stand nowhere in the journal. Nothing the harness said may be lost
    without a word: not a chunk, not the reply of a turn nobody asked for,
    not the result of a helper. ``lines``: the journal; only the last line of
    a key counts, as for a reader."""
    last: dict[str, dict] = {}
    for line in lines:
        last[line.get("key") or f"n{line['n']}"] = line
    kept = []
    # A result is replaced when the step goes on; an earlier line still has it.
    kept += [(line.get("data") or {}).get("result") for line in lines]
    for line in sorted(last.values(), key=lambda x: (x.get("ts") or "", x["n"])):
        data = line.get("data") or {}
        kept += [data.get("text"), (line.get("cause") or {}).get("text"), line.get("text")]
    journal = _squeezed("".join(str(t) for t in kept if t))
    pieces: list[tuple[str, str]] = []
    for op in ops:
        update = (op.payload.get("update") or {}) if op.kind == "update" else {}
        if update.get("sessionUpdate") in ("agent_message_chunk", "agent_thought_chunk"):
            pieces.append((op.op_id, (update.get("content") or {}).get("text")))
        elif op.kind == "report" and op.payload.get("session") == "chat":
            pieces += [(op.op_id, op.payload.get(k)) for k in ("text", "thought", "summary")]
        elif op.kind == "user":
            pieces.append((op.op_id, op.payload.get("text")))
    # Colour codes of a tool's output and what was cut for length are no loss.
    return [f"{op_id}: {str(text)[:80]!r}" for op_id, text in pieces
            if text and _squeezed(text)[:2000] not in journal]
