"""A long chat out of a recorded one: python3 long.py <recorded session> <new session> <chat> <turns> [<gap>]

Takes the journal the daemon wrote for one short turn and writes its lines again
and again, as many turns of a new session, each with its own ids, times and
words. The ingester reads it like any other journal. `gap`: behind that turn
stands a line that broke off, as a full disk or a crash leaves it."""
import copy
import glob
import json
import os
import sys
from datetime import datetime, timedelta, timezone

recorded, session, chat, turns = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
gap = int(sys.argv[5]) if len(sys.argv) > 5 else None
source = glob.glob(f"/shared/home/.mc/agents/stand/omp-sessions/*/.mc/journal/{recorded}.jsonl")[0]
lines = [json.loads(line) for line in open(source)]
first = next(i for i, x in enumerate(lines) if x["type"] == "message")
last = next(i for i, x in enumerate(lines) if x["type"] == "turn_ended")
head, turn = lines[:first], [x for x in lines[first:last + 1] if x["type"] != "state"]
old = {"turn": lines[last]["turn"], "message": lines[first]["id"]}
begun = datetime.fromisoformat(lines[first]["at"].replace("Z", "+00:00"))
now = datetime.now(timezone.utc)

out = [{**x, "session": session, "chat": chat} if x["type"] == "opened" else x for x in head]
for n in range(turns):
    shift = now - timedelta(minutes=turns + 50 - n) - begun
    # As in the development server: one question that is very long, and one word that is.
    asked = f"{'x' * 300} {'A long message. ' * 320}" if n == 148 else f"Question {n + 1}"
    said = f"Answer {n + 1}. " + "It has a few words more than the question. " * 3

    def moved(v):
        if isinstance(v, dict):
            return {k: moved(x) for k, x in v.items()}
        if isinstance(v, list):
            return [moved(x) for x in v]
        if not isinstance(v, str):
            return v
        v = v.replace(old["turn"], f"t-{n:012x}").replace(old["message"], f"00000000-0000-4000-8000-{int(session[-6:], 16) % 65536:04x}{n:08x}")
        try:
            at = datetime.fromisoformat(v.replace("Z", "+00:00")) if len(v) == 24 and v[10] == "T" else None
        except ValueError:
            at = None
        return (at + shift).isoformat(timespec="milliseconds").replace("+00:00", "Z") if at else v

    for x in turn:
        x = moved(copy.deepcopy(x))
        data = x.get("data", {})
        if x["type"] == "message":
            x["text"] = asked
        elif data.get("role") == "user":
            data["text"] = asked
        elif data.get("role") == "assistant":
            data["text"] = said
        for k in ("native_ref", "native_parent"):
            if x.get(k):
                x[k] = f"{n:05x}{x[k][:3]}"
        out.append(x)
    if n + 1 == gap:
        out.append(None)
path = os.path.join(os.path.dirname(source), f"{session}.jsonl")
with open(path + ".part", "w") as f:
    n = 0
    for x in out:
        if x is None:
            f.write('{"n": 0, "at": "2026-\n')
            continue
        n += 1
        f.write(json.dumps({**x, "n": n}, ensure_ascii=False) + "\n")
os.rename(path + ".part", path)
