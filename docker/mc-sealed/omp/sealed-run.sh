#!/bin/sh
# sealed-run — the harness of a sealed omp place (ADR-110 PR 5). Started by
# seal-entrypoint after the seal check (and this image's place check) passed.
#
# Two processes, no tmux, no bridge task loop, no bootstrap:
#   - the omp chat daemon (acp_chat.py --serve): MC's chat transport reaches
#     it through `docker exec … acp_chat_ctl.py` (OMP_ACP_CHAT_SOCKET on the
#     /tmp tmpfs, so no socket file outlives the container);
#   - the heartbeat (sealed_heartbeat.py).
# Whichever exits first takes the other with it; the container then exits
# and the backend's sealed-place watch reads the code from outside.
set -eu
export PYTHONPATH="/opt/omp-bridge${PYTHONPATH:+:$PYTHONPATH}"
mkdir -p "${OMP_DEFAULT_CWD:-/work}"

python3 /opt/omp-bridge/acp_chat.py --serve &
CHAT_PID=$!
python3 /opt/mc-seal/omp/sealed_heartbeat.py &
BEAT_PID=$!

stop() {
    kill -TERM "$CHAT_PID" "$BEAT_PID" 2>/dev/null || true
    wait "$CHAT_PID" 2>/dev/null || true
    exit 143
}
trap stop TERM INT

while kill -0 "$CHAT_PID" 2>/dev/null && kill -0 "$BEAT_PID" 2>/dev/null; do
    sleep 2
done
set +e
if ! kill -0 "$CHAT_PID" 2>/dev/null; then
    wait "$CHAT_PID"; code=$?
else
    wait "$BEAT_PID"; code=$?
fi
kill -TERM "$CHAT_PID" "$BEAT_PID" 2>/dev/null || true
[ "$code" -eq 0 ] && code=1
exit "$code"
