#!/usr/bin/env python3
"""A fake `omp acp` with sub-agents: a turn starts one that starts another.

What it copies is measured on omp 18.14.2: `session/cancel` ends the turn and
leaves both sub-agents working, without an event; `/jobs kill all` answers for
the session's own job and ends the nested one through it; `/jobs` counts the
whole tree; the process takes them along when it exits on its own terms.

Each helper writes `<cwd>/<name>.txt` after FAKE_WORK_S seconds — the file is
the proof that it went on. Every prompt is logged to `<cwd>/prompts.log`.

FAKE_MODE: ``ok`` · ``stubborn`` (jobs never end by command) · ``no_command``
(`/jobs` not offered) · ``odd_answer`` (the command answers something else) ·
``hang`` (answers no command, ignores the end of its input and SIGTERM).
"""
import json
import os
import signal
import sys
import threading
import time

MODE = os.environ.get("FAKE_MODE", "ok")
WORK_S = float(os.environ.get("FAKE_WORK_S", "1.0"))
TURN = os.environ.get("FAKE_TURN", "open")  # "open": runs until cancelled; "ends"
_lock = threading.Lock()
jobs: dict = {}  # name -> {"stop": Event, "parent": name | None}
turn = {"id": None}


def send(obj):
    with _lock:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
        sys.stdout.flush()


def update(**fields):
    send({"method": "session/update", "params": {"sessionId": "s1", "update": fields}})


def say(text):
    update(sessionUpdate="agent_message_chunk", messageId="m", content={"type": "text", "text": text})


def helper(name, parent):
    stop = threading.Event()
    jobs[name] = {"stop": stop, "parent": parent}

    def work():
        if not stop.wait(WORK_S):
            with open(f"{name}.txt", "w") as fh:
                fh.write("done")
        jobs.pop(name, None)

    threading.Thread(target=work, daemon=True).start()


def command(rid, text):
    if MODE == "hang":
        return
    if MODE == "odd_answer":
        say("What would you like to know about jobs?")
    elif text == "/jobs kill all":
        own = [n for n, j in jobs.items() if j["parent"] is None]
        if MODE != "stubborn":
            for name in own:
                jobs[name]["stop"].set()
            # The nested one ends a moment later, through its parent.
            threading.Timer(0.1, lambda: [j["stop"].set() for j in list(jobs.values())]).start()
        update(sessionUpdate="tool_call_update", toolCallId="t1", status="in_progress",
               rawOutput={"content": [{"type": "text", "text": "Running agent outer..."}]})
        say(f"Cancelled {len(own)} background job." if own else "No running background jobs to cancel.")
    elif not jobs:
        say("No background jobs running. (Background jobs run async tools)")
    else:
        say(f"Background Jobs\nRunning: {len(jobs)}\n\n```text\n[outer] task (running)\n```")
    send({"id": rid, "result": {"stopReason": "end_turn"}})


def main():
    if MODE == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for line in sys.stdin:
        msg = json.loads(line)
        rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method == "session/cancel":
            if turn["id"] is not None:
                send({"id": turn["id"], "result": {"stopReason": "cancelled"}})
                turn["id"] = None
        elif method in ("session/new", "session/load"):
            send({"id": rid, "result": {"sessionId": "s1"}})
            names = ["context"] if MODE == "no_command" else ["context", "jobs"]
            update(sessionUpdate="available_commands_update",
                   availableCommands=[{"name": n, "description": n} for n in names])
        elif method == "session/prompt":
            text = params["prompt"][0]["text"]
            with open("prompts.log", "a") as fh:
                fh.write(text + "\n")
            if text.startswith("/jobs"):
                command(rid, text)
            elif text == "delegate":
                update(sessionUpdate="tool_call", toolCallId="t1", title="helper", kind="other",
                       status="pending", rawInput={})
                helper("outer", None)
                helper("nested", "outer")
                say("working on it")
                if TURN == "open":
                    turn["id"] = rid
                else:
                    send({"id": rid, "result": {"stopReason": "end_turn"}})
            else:
                say("answer")
                send({"id": rid, "result": {"stopReason": "end_turn"}})
        elif rid is not None:
            send({"id": rid, "result": {}})
    while MODE == "hang":
        time.sleep(1)


if __name__ == "__main__":
    main()
