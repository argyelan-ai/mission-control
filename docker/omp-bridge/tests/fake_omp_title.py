#!/usr/bin/env python3
"""A stand-in for `omp --no-session ... -p <prompt>` (test_acp_chat_title.py).

It records how it was started (argv, a few environment names, the working
folder) as ONE line written at once to $FAKE_TITLE_LOG, then does what
$FAKE_TITLE_MODE says:

  ok     print $FAKE_TITLE_OUT (default "Fixing the importer") and exit 0
  fail   exit 3 without output
  slow   wait $FAKE_TITLE_SLOW seconds (default 0.4), then as ok
  sleep  start a child that sleeps, write both pids to $FAKE_TITLE_PIDS, then sleep
  escape as sleep, but the child has a session of its own (no kill of the group reaches it)
"""
import json
import os
import subprocess
import sys
import time

question = sys.stdin.read()
record = {"argv": sys.argv[1:], "stdin": question, "cwd": os.getcwd(),
          "role": os.environ.get("MC_SESSION_ROLE"), "marker": os.environ.get("FAKE_MARKER")}
with open(os.environ["FAKE_TITLE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\n")

mode = os.environ.get("FAKE_TITLE_MODE", "ok")
if mode == "fail":
    sys.exit(3)
if mode in ("sleep", "escape"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=mode == "escape")
    with open(os.environ["FAKE_TITLE_PIDS"], "w", encoding="utf-8") as fh:
        fh.write(json.dumps([os.getpid(), child.pid]))
    time.sleep(60)
    sys.exit(0)
if mode == "slow":
    time.sleep(float(os.environ.get("FAKE_TITLE_SLOW", "0.4")))
print(os.environ.get("FAKE_TITLE_OUT", "Fixing the importer"))
