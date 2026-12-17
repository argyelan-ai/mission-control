#!/usr/bin/env python3
"""Offline proof on the REAL omp: a chat whose session ran on a model that is gone loads again.

The bug (17.12.2026): after a runtime switch omp refused ``session/load`` of
every session of the old model — ``Could not restore model mc-openai/<id>``
— with or without ``--model`` (#1174's claim). The fix
(docker/omp-bridge/model_alias.py): former model ids become aliases of the
current endpoint, written by render-omp-config.sh (from the agent's omp
sessions) and by the chat daemon when a load still fails; the daemon then
pins the runtime's model and never offers an alias.

Everything runs in ONE throwaway container with ``--network none``, as the
image's ``agent`` user, with this checkout's docker/omp-bridge mounted
read-only and a stand-in engine on 127.0.0.1 that records the model of
every request. The real ``omp acp`` is driven by the real chat daemon
(``acp_chat.ChatSession``, the production client factory).

Synthetic mode (default — no private data, anyone can run it):

  1. render on Model-A-Old, a chat turn on it (omp writes the session);
  2. "heal": models.yml as a render BEFORE this fix leaves it (the new model
     only), a fresh daemon on Model-B-New loads the session — expected:
     no error card, same session, 2 children (refused + healed), the alias
     not offered, the next message reaches the engine as Model-B-New;
  3. "render": a render WITH this fix (alias from the session file), a fresh
     daemon — expected: loads on the first child, message as Model-B-New.

Copy mode (``--omp-home <copy of an agent's ~/.omp> --session <id>``): the
copy is copied once more (never changed), its endpoint is pointed at the
stand-in engine, step 2 runs against that session as the copy's models.yml
is, then step 3 after a render with this fix. No key is printed.

Sabotage (``--sabotage``): the daemon's heal is switched off in a patched
copy of acp_chat.py — step 2 must then fail with ``model_missing``.

  python3 scripts/tests/omp_model_restore/restore_real_omp.py [--image mc-omp-agent:latest]
  python3 scripts/tests/omp_model_restore/restore_real_omp.py --sabotage
  python3 scripts/tests/omp_model_restore/restore_real_omp.py --omp-home <dir> --session <id>

Exit 0 when every step came out as expected (with ``--sabotage``: when the
sabotaged heal fails the way the bug did).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
BRIDGE = REPO / "docker" / "omp-bridge"
HEAL_LINE = "        if self._driver != \"omp\" or self._models_dir is None:\n            return None\n        selector = missing_model("

DRIVER = r'''
import json, os, re, subprocess, sys, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, "/opt/bridge-test")
import acp_chat, acp_chat_events, acp_client, acp_model, model_alias

SEEN = []
class Engine(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        body = json.dumps({"object": "list", "data": []}).encode()
        self.send_response(200); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        SEEN.append(req.get("model"))
        cid = "chatcmpl-" + uuid.uuid4().hex[:8]
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        for delta, fin in (({"role": "assistant", "content": ""}, None), ({"content": "DONE"}, None), ({}, "stop")):
            obj = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                   "model": req.get("model"), "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}
            if fin:
                obj["usage"] = {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}
            self.wfile.write(("data: " + json.dumps(obj) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
srv = ThreadingHTTPServer(("127.0.0.1", 18000), Engine)
threading.Thread(target=srv.serve_forever, daemon=True).start()

CWD = "/workspace"
os.makedirs(CWD, exist_ok=True)
SESSIONS = acp_chat_events.session_dir(cwd=CWD)
AGENT = SESSIONS.parent.parent
MODELS = AGENT / "models.yml"
STATE = "/tmp/chat-state"

def render(model):
    env = dict(os.environ, OPENAI_MODEL=model, OPENAI_BASE_URL="http://127.0.0.1:18000/v1",
               OPENAI_API_KEY="sk-noauth", OMP_CONTEXT_WINDOW="131072", OMP_MAX_TOKENS="16384")
    r = subprocess.run(["bash", "/opt/bridge-test/render-omp-config.sh", "--no-bootstrap"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
    return r.stdout.strip().splitlines()[-1]

def strip_aliases():
    """models.yml as a render before this fix leaves it: the current model only."""
    text = MODELS.read_text()
    i = text.find('\n      - id: "')
    if i != -1:
        MODELS.write_text(text[:i + 1])
    (AGENT / "model-aliases").write_text("")

def errors_of(path, offset=0):
    """The error cards written after `offset` (a copy's older cards are history)."""
    out = []
    fh = open(path, encoding="utf-8")
    fh.seek(offset)
    for line in fh:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("customType") in ("chat_error",):
            out.append((e.get("data") or {}).get("detail") or (e.get("data") or {}).get("code"))
    return out

def daemon(selector, pointer=None):
    os.makedirs(STATE, exist_ok=True)
    if pointer is not None:
        with open(os.path.join(STATE, "acp-chat.json"), "w") as fh:
            json.dump(pointer, fh)
    made = []
    def factory():
        c = acp_client.ACPClient(cwd=CWD, env=acp_chat.chat_child_env(os.environ))
        made.append(c)
        return c
    sess = acp_chat.ChatSession(client_factory=factory, cwd=CWD, state_dir=STATE, sessions_dir=SESSIONS,
                                driver="omp", model=selector, model_resolver=lambda: selector,
                                elicitation=True, models_dir=AGENT)
    return sess, made

def step(name, selector, pointer):
    del SEEN[:]
    before = os.path.getsize(pointer["transcript"]) if pointer and os.path.exists(pointer.get("transcript") or "") else 0
    sess, made = daemon(selector, pointer)
    sess.start()
    st = sess.state()
    offered = acp_model.offered_models(st.get("configOptions"))
    cur = next((o.get("currentValue") for o in st.get("configOptions") or [] if o.get("id") == "model"), None)
    ok = sess.prompt("danke")["ok"]
    idle = sess.wait_idle(120)
    out = {"step": name, "children": len(made), "sessionId": st.get("sessionId"),
           "loaded_same_session": st.get("sessionId") == (pointer or {}).get("sessionId"),
           "errors": errors_of(sess.transcript_path, before if str(sess.transcript_path) == pointer.get("transcript") else 0), "model_after_load": cur,
           "offered_mc": [m for m in offered if m.startswith("mc-openai/")],
           "prompt_ok": ok, "idle": idle, "engine_models": list(SEEN),
           "registry": [m.strip('"') for m in re.findall(r"^      - id: (.+)$", MODELS.read_text(), re.M)]}
    sess.close()
    print("STEP " + json.dumps(out), flush=True)
    return out

mode = os.environ["PROOF_MODE"]
if mode == "synthetic":
    old, new = "Model-A-Old", "Model-B-New"
    print("RENDER " + render(old), flush=True)
    sess, _ = daemon(f"mc-openai/{old}")
    sess.start(); sess.prompt("hello"); sess.wait_idle(120)
    pointer = {"sessionId": sess.state()["sessionId"], "transcript": str(sess.transcript_path)}
    print("FIRST " + json.dumps({"sessionId": pointer["sessionId"], "engine_models": list(SEEN)}), flush=True)
    sess.close()
    print("RENDER " + render(new), flush=True)
    strip_aliases()
    step("heal", f"mc-openai/{new}", pointer)
    print("RENDER " + render(new), flush=True)
    step("render", f"mc-openai/{new}", pointer)
else:
    sid, selector = os.environ["PROOF_SESSION"], os.environ["PROOF_MODEL"]
    text = MODELS.read_text()
    MODELS.write_text(re.sub(r"(?m)^    baseUrl: .*$", "    baseUrl: http://127.0.0.1:18000/v1", text))
    copies = sorted((SESSIONS / ".mc").glob(f"*_{sid}.jsonl"))
    pointer = {"sessionId": sid, "transcript": str(copies[-1]) if copies else ""}
    step("heal", selector, pointer)
    # The deterministic half on the same data: a render with this fix, the
    # healed alias list emptied — every former id comes from the sessions.
    (AGENT / "model-aliases").write_text("")
    print("RENDER " + render(selector.split("/", 1)[1]), flush=True)
    step("render", selector, pointer)
'''


def expected(steps: dict, new: str, sabotage: bool) -> list[str]:
    """What is wrong, as sentences; empty = as expected."""
    bad = []
    heal = steps.get("heal")
    if heal is None:
        return ["the heal step did not run"]
    if sabotage:
        if heal["errors"] != ["model_missing"] or heal["loaded_same_session"]:
            bad.append(f"sabotaged heal should fail with model_missing: {heal}")
        return bad
    for name, s in steps.items():
        n = 1 if name == "render" else 2
        checks = {
            "no error card": s["errors"] == [],
            "same session loaded": s["loaded_same_session"],
            f"{n} omp child(ren)": s["children"] == n,
            "runtime model pinned": s["model_after_load"] == new,
            "alias not offered": s["offered_mc"] == [new],
            "message sent": s["prompt_ok"] and s["idle"],
            "engine saw only the new model": bool(s["engine_models"])
            and set(s["engine_models"]) == {new.split("/", 1)[1]},
        }
        bad += [f"{name}: {k} — {s}" for k, ok in checks.items() if not ok]
    return bad


def run(image: str, bridge: Path, omp_home: Path | None, session: str | None, model: str | None) -> tuple[str, int]:
    args = ["docker", "run", "--rm", "--network", "none", "-u", "agent", "-w", "/workspace",
            "-v", f"{bridge}:/opt/bridge-test:ro",
            "-e", "HOME=/home/agent", "-e", "OMP_PROFILE=mc-agent", "-e", "OMP_HOME=/home/agent/.omp",
            "-e", "OMP_DRIVER=acp", "-e", "OMP_ACP_PERMISSIONS=yolo", "-e", "OMP_BROWSER_CDP_TARGET=off",
            "-e", "PYTHONPATH=/opt/bridge-test"]
    if omp_home is not None:
        args += ["-v", f"{omp_home}:/home/agent/.omp", "-e", "PROOF_MODE=copy",
                 "-e", f"PROOF_SESSION={session}", "-e", f"PROOF_MODEL={model}"]
    else:
        args += ["-e", "PROOF_MODE=synthetic"]
    args += ["--entrypoint", "python3", image, "-c", DRIVER]
    r = subprocess.run(args, capture_output=True, text=True, timeout=900)
    return r.stdout + r.stderr, r.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--image", default="mc-omp-agent:latest")
    ap.add_argument("--omp-home", type=Path, help="a COPY of an agent's ~/.omp (copied again, never changed)")
    ap.add_argument("--session", help="copy mode: the omp session id to load")
    ap.add_argument("--model", help="copy mode: the runtime's selector (default: OMP_MODEL_SELECTOR in its omp.env)")
    ap.add_argument("--sabotage", action="store_true", help="switch the daemon's heal off: must fail")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="omp-restore-proof-") as tmp:
        tmp_path = Path(tmp)
        bridge = BRIDGE
        if a.sabotage:
            bridge = tmp_path / "bridge"
            shutil.copytree(BRIDGE, bridge, ignore=shutil.ignore_patterns("tests", "__pycache__"))
            src = (bridge / "acp_chat.py").read_text()
            assert src.count(HEAL_LINE) == 1, "acp_chat._heal_gone_model changed: update the script"
            (bridge / "acp_chat.py").write_text(src.replace(HEAL_LINE, "        return None\n" + HEAL_LINE))
        home = None
        new = "mc-openai/Model-B-New"
        if a.omp_home is not None:
            if not a.session:
                ap.error("--omp-home needs --session")
            home = tmp_path / "omp"
            shutil.copytree(a.omp_home, home, symlinks=True)
            new = a.model
            if not new:
                env = (home / "omp.env").read_text(encoding="utf-8")
                new = next((ln.split("=", 1)[1] for ln in env.splitlines()
                            if ln.startswith("OMP_MODEL_SELECTOR=")), "")
            home.chmod(0o777)
        out, rc = run(a.image, bridge, home, a.session, new)
        steps = {}
        for line in out.splitlines():
            if line.startswith(("STEP ", "FIRST ", "RENDER ")):
                print(line)
            if line.startswith("STEP "):
                s = json.loads(line[5:])
                steps[s["step"]] = s
        bad = expected(steps, new, a.sabotage)
        if rc != 0 or bad:
            print(out[-4000:] if rc != 0 else "", file=sys.stderr)
            for b in bad:
                print("FAIL " + b)
            return 1
        print("PASS" + (" (sabotaged heal failed as the bug did)" if a.sabotage else ""))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
