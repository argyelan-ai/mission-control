#!/bin/sh
# seal-entrypoint — start and watch the loopback forwarder, run the seal
# check, then the harness (ADR-114 §4, §8 a).
#
#   127.0.0.1:18080  ──socat──►  /run/mc-egress/egress.sock  ──►  egress guard
#
# The forwarder copies bytes and understands nothing. One fixed command line:
#   -t 3600        half-close timeout = the model stream timeout (socat's
#                  0.5 s default loses the answer of a client that closes
#                  its write side early)
#   max-children   fixed; above it, new connections wait in the backlog
# It connects per request, so a guard restart needs nothing in here.
#
# Fail closed: the forwarder dies → the container exits (20); the seal check
# fails → the container exits with the check's code and the harness never
# starts. Exit codes: seal_check.py (10–19), 20 forwarder not listening or
# died, otherwise the harness's own code.
set -eu

FORWARDER_PORT=18080
FORWARDER_MAX_CHILDREN=16
FORWARDER_STREAM_TIMEOUT_S=3600
EGRESS_SOCKET=/run/mc-egress/egress.sock
SEAL_CHECK=${MC_SEAL_CHECK:-/usr/local/bin/seal-check}
EXIT_FORWARDER=20

# A dead child stays a zombie until it is reaped, and `kill -0` succeeds on a
# zombie: read the process state instead.
alive() {
    state=$(sed -n 's/^.*) \(.\).*$/\1/p' "/proc/$1/stat" 2>/dev/null) || return 1
    [ -n "$state" ] && [ "$state" != Z ] && [ "$state" != X ]
}

forwarder_listening() {
    # 127.0.0.1:18080 in /proc/net/tcp is 0100007F:46A0, state 0A (LISTEN)
    grep -q " 0100007F:$(printf '%04X' "$FORWARDER_PORT") 00000000:0000 0A " /proc/net/tcp
}

socat -t "$FORWARDER_STREAM_TIMEOUT_S" \
    "TCP-LISTEN:${FORWARDER_PORT},bind=127.0.0.1,reuseaddr,fork,max-children=${FORWARDER_MAX_CHILDREN}" \
    "UNIX-CONNECT:${EGRESS_SOCKET}" &
FORWARDER_PID=$!

tries=0
until forwarder_listening; do
    if ! alive "$FORWARDER_PID" || [ "$tries" -ge 50 ]; then
        echo '{"seal_entrypoint":"fail","code":20,"detail":"forwarder_not_listening"}'
        kill "$FORWARDER_PID" 2>/dev/null || true
        exit "$EXIT_FORWARDER"
    fi
    tries=$((tries + 1))
    sleep 0.1
done

set +e
"$SEAL_CHECK"
code=$?
set -e
if [ "$code" -ne 0 ]; then
    kill "$FORWARDER_PID" 2>/dev/null || true
    exit "$code"
fi

if [ "$#" -eq 0 ]; then
    set -- sleep infinity
fi
"$@" &
HARNESS_PID=$!

stop() {
    kill -TERM "$HARNESS_PID" "$FORWARDER_PID" 2>/dev/null || true
    wait "$HARNESS_PID" 2>/dev/null || true
    exit 143
}
trap stop TERM INT

# Watch both: whichever goes first takes the other with it.
while :; do
    if ! alive "$FORWARDER_PID"; then
        echo '{"seal_entrypoint":"fail","code":20,"detail":"forwarder_died"}'
        kill -TERM "$HARNESS_PID" 2>/dev/null || true
        exit "$EXIT_FORWARDER"
    fi
    if ! alive "$HARNESS_PID"; then
        set +e
        wait "$HARNESS_PID"
        code=$?
        kill -TERM "$FORWARDER_PID" 2>/dev/null || true
        exit "$code"
    fi
    sleep 1
done
