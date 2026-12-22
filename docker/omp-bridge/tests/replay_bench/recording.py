"""ACP recordings -> a neutral list of ops.

Two formats exist and both load:
  * `rpc/acp-*.ndjson`            one JSON-RPC message per line (both directions mixed,
                                  no direction field, no prompts)
  * a third direction `ext`: a line of the chat extension (mc-chat-ext.mjs), as the
    daemon's own recording (acp_chat_journal.wire_tap) writes it. A second `initialize`
    in one file = the daemon was killed and a new one went on.
  * `rpc/omp-*/NN-*.ndjson`       `{"t": seconds, "dir": "<-"|"->", "msg": {...}}` per line
                                  (`<-` from the agent, `->` from the chat service)

What the chat daemon does with the wire is mirrored, not invented: updates
that arrive while `session/load` runs are a muted replay (state only, no
chat lines — acp_chat `_muted_replay`); a permission request and our answer
become two lines; a recording that starts in the middle of a turn gets an
implicit turn start.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .model import Op, Scenario

_FROM_AGENT_METHODS = ("session/update", "session/request_permission", "elicitation/create")


def _direction(obj: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if "msg" in obj and "dir" in obj and isinstance(obj["msg"], dict):
        return str(obj["dir"]), obj["msg"]
    msg = obj
    method = msg.get("method")
    if method:
        if method in _FROM_AGENT_METHODS or str(method).startswith("fs/"):
            return "<-", msg
        return "->", msg
    result = msg.get("result")
    # Our answers to the agent's requests carry these keys; every other
    # result in a plain recording is the agent answering us.
    if isinstance(result, dict) and ("outcome" in result or "action" in result):
        return "->", msg
    return "<-", msg


def _is_quiet(method: Any, msg: dict[str, Any], ops: list[Op]) -> bool:
    """`/jobs …` right after the end of a stopped turn: sent by the daemon,
    kept out of the chat (acp_chat `_ask_quietly`)."""
    if method != "session/prompt" or not (_prompt_text(msg.get("params") or {}) or "").startswith("/jobs"):
        return False
    kinds = [op.kind for op in ops if op.kind in ("user", "cancel")]
    return bool(kinds) and kinds[-1] == "cancel"


def _prompt_text(params: dict[str, Any]) -> Optional[str]:
    parts = []
    for block in params.get("prompt") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts) if parts else None


def load_recording(path: Path) -> Scenario:
    path = Path(path)
    name = path.stem
    ops: list[Op] = []
    tool_names: dict[str, str] = {}
    skipped: dict[str, int] = {}
    pending_permission: dict[Any, dict[str, Any]] = {}
    pending_elicitation: dict[Any, str] = {}
    load_ids: set[Any] = set()
    replaying = False
    chat: Optional[str] = None
    quiet: Any = None

    def skip(what: str) -> None:
        skipped[what] = skipped.get(what, 0) + 1

    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        obj = json.loads(raw)
        direction, msg = _direction(obj)
        op_id = f"{name}:{lineno}"
        if direction == "ext":
            # The extension runs in every session of the process.
            ops.append(Op(op_id, "report", {
                **msg, "session": "chat" if msg.get("session") == chat else "sub-agent"}))
            continue
        if direction == "->" and isinstance((msg.get("params") or {}).get("sessionId"), str):
            chat = msg["params"]["sessionId"]
        method = msg.get("method")
        rpc_id = msg.get("id")

        if direction == "->":
            if method == "initialize" and ops:
                ops.append(Op(op_id, "process_gone", {}))
                replaying, quiet = False, None
            elif quiet is None and _is_quiet(method, msg, ops):
                quiet = rpc_id  # the daemon's own question after a stop
                skip("quiet-command")
            elif method == "session/load":
                load_ids.add(rpc_id)
                replaying = True
            elif method == "session/prompt":
                ops.append(Op(op_id, "user", {"text": _prompt_text(msg.get("params") or {})}))
            elif method == "session/cancel":
                ops.append(Op(op_id, "cancel", {}))
            elif method is None and rpc_id in pending_permission:
                params = pending_permission.pop(rpc_id)
                outcome = (msg.get("result") or {}).get("outcome") or {}
                choice = outcome.get("optionId") or outcome.get("outcome") or "cancelled"
                ops.append(Op(op_id, "permission_outcome", {"params": params, "choice": str(choice)}))
            elif method is None and rpc_id in pending_elicitation:
                eid = pending_elicitation.pop(rpc_id)
                result = msg.get("result") or {}
                action = result.get("action")
                status = {"accept": "answered", "decline": "declined"}.get(action, "cancelled")
                content = result.get("content") if action == "accept" else None
                ops.append(Op(op_id, "elicitation_result",
                              {"id": eid, "status": status, "content": content}))
            else:
                skip(method or "response")
            continue

        # from the agent
        if quiet is not None:
            skip("quiet-answer")
            if rpc_id == quiet and method is None:
                quiet = None
            continue
        if method == "session/update":
            if replaying:
                skip("muted-replay-update")
                continue
            params = msg.get("params") or {}
            update = params.get("update") or {}
            call_id, tool_name = update.get("toolCallId"), update.get("name")
            if update.get("sessionUpdate") == "tool_call" and call_id and isinstance(tool_name, str):
                tool_names[call_id] = tool_name
            ops.append(Op(op_id, "update", params))
        elif method == "session/request_permission":
            params = msg.get("params") or {}
            pending_permission[rpc_id] = params
            ops.append(Op(op_id, "permission", params))
        elif method == "elicitation/create":
            params = msg.get("params") or {}
            eid = f"el-{rpc_id}"
            pending_elicitation[rpc_id] = eid
            ops.append(Op(op_id, "elicitation", {
                "id": eid, "message": str(params.get("message") or ""),
                "schema": params.get("requestedSchema"), "mode": params.get("mode", "form"),
            }))
        elif method:
            skip(method)
        elif "result" in msg:
            if rpc_id in load_ids:
                replaying = False
                continue
            result = msg.get("result") or {}
            if isinstance(result, dict) and "stopReason" in result:
                ops.append(Op(op_id, "turn_end", {
                    "stopReason": result.get("stopReason"), "usage": result.get("usage")}))
            else:
                skip("result")
        elif "error" in msg:
            if rpc_id in load_ids:
                replaying = False
            err = msg.get("error") or {}
            ops.append(Op(op_id, "turn_error", {"message": str(err.get("message") or "error")}))

    if ops and ops[0].kind != "user":
        # A recording that starts mid-turn (or one that never recorded the prompt).
        ops.insert(0, Op(f"{name}:0", "user", {"text": None}))
    return Scenario(name=name, ops=ops, tool_names=tool_names, skipped=skipped)


def discover(root: Path) -> list[Path]:
    """Every recording the bench plays: the plain fixtures and the wrapped ones."""
    paths = sorted(Path(root).glob("acp-*.ndjson"))
    for sub in sorted(p for p in Path(root).iterdir() if p.is_dir()):
        paths += sorted(sub.glob("[0-9][0-9]-*.ndjson"))
    return paths
