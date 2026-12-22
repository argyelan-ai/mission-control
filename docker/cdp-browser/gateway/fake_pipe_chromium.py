#!/usr/bin/env python3
"""Stand-in for `chromium --remote-debugging-pipe` in test_agent_browser.py:
NUL-separated JSON on fd 3 (commands) and fd 4 (answers), stdlib only.

It keeps Chromium's rules the bridge depends on: a session only exists after
an attach, `Target.attachedToTarget` is sent on the parent session before the
attach is answered, and detaching a session answers nothing it still owed.
`Test.*` commands steer it from a test. argv is echoed by Browser.getVersion.
"""
import json
import os
import sys

targets = {"P1": {"targetId": "P1", "type": "page", "title": "one", "url": "about:blank"}}
sessions = {}
discovering = set()  # parent sessions with Target.setDiscoverTargets (None = root)
count = 1  # P1 exists


def send(msg):
    data = json.dumps(msg).encode() + b"\0"
    while data:
        data = data[os.write(4, data):]


def attach(parent, target):
    global count
    count += 1
    sid = f"S{count}"
    sessions[sid] = target
    event = {"method": "Target.attachedToTarget",
             "params": {"sessionId": sid, "targetInfo": targets.get(target, {"targetId": target, "type": "browser"})}}
    if parent:
        event["sessionId"] = parent
    send(event)
    return {"sessionId": sid}


def announce(tid, to=None):
    for sid in [s for s in (discovering if to is None else to) if s is None or s in sessions]:
        send({"method": "Target.targetCreated", "params": {"targetInfo": targets[tid]}, **({"sessionId": sid} if sid else {})})


def handle(msg):
    global count
    method, params, sid = msg["method"], msg.get("params") or {}, msg.get("sessionId")
    reply = {"id": msg["id"]}
    if sid:
        reply["sessionId"] = sid
    if sid and sid not in sessions:
        return send({**reply, "error": {"code": -32001, "message": "Session with given id not found."}})
    result = {}
    if method == "Browser.getVersion":
        result = {"product": "Fake/1", "userAgent": "UA", "protocolVersion": "1.3", "jsVersion": "1",
                  "revision": "r", "argv": sys.argv[1:]}
    elif method == "Target.getTargets":
        result = {"targetInfos": list(targets.values())}
    elif method == "Target.attachToBrowserTarget":
        result = attach(sid, "browser")
    elif method == "Target.attachToTarget":
        if params["targetId"] not in targets:
            return send({**reply, "error": {"code": -32602, "message": "No target with given id found"}})
        result = attach(sid, params["targetId"])
    elif method == "Target.detachFromTarget":
        sessions.pop(params["sessionId"], None)
    elif method == "Target.createTarget":
        count += 1
        tid = f"P{count}"
        targets[tid] = {"targetId": tid, "type": "page", "title": "", "url": params["url"]}
        announce(tid)
        result = {"targetId": tid}
    elif method == "Target.setDiscoverTargets":
        discovering.add(sid)
        for tid in targets:
            announce(tid, [sid])
    elif method == "Target.closeTarget":
        targets.pop(params["targetId"], None)
        for s in [s for s, t in sessions.items() if t == params["targetId"]]:
            sessions.pop(s)
            send({"method": "Target.detachedFromTarget", "params": {"sessionId": s, "targetId": params["targetId"]}})
        result = {"success": True}
    elif method == "Test.echo":
        result = {"params": params, "sessions": sorted(sessions)}
    elif method == "Test.event":
        send({"method": "Test.happened", "params": params, **({"sessionId": sid} if sid else {})})
    elif method == "Test.silent":
        return None
    elif method in ("Browser.close", "Test.crash"):
        send({**reply, "result": {}})
        os._exit(0 if method == "Browser.close" else 9)
    send({**reply, "result": result})


buf = b""
while True:
    chunk = os.read(3, 65536)
    if not chunk:
        break
    buf += chunk
    while b"\0" in buf:
        raw, buf = buf.split(b"\0", 1)
        handle(json.loads(raw))
