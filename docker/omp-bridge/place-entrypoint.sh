#!/bin/sh
# place-entrypoint — PID 1 of a chat's place (ADR-121 §4): the fleet's omp
# image with another entrypoint. No network, one socket out:
#
#   127.0.0.1:18080  ──socat──►  /run/mc/egress.sock  ──►  the place guard
#
# No bootstrap, no tmux, no task loop, no browser relay: the chat daemon is
# the only harness process. Fail closed, exit codes:
#   20 forwarder not listening or died · 21 a secret that must never be in a
#   place · 22 a value is missing · 1, 10, 13, 18 place_check.py · otherwise
#   the daemon's own
#
# The MC_PLACE_* paths are for the tests.
set -eu

FORWARDER_PORT=18080
FORWARDER_MAX_CHILDREN=64   # a browser opens many connections at once
RUN_DIR=${MC_PLACE_RUN_DIR:-/run/mc}
GITHUB_KEY=${MC_PLACE_GITHUB_KEY:-/run/mc-keys/github}
BRIDGE_DIR=${MC_PLACE_BRIDGE_DIR:-/opt/omp-bridge}
LISTENING=${MC_PLACE_TCP:-/proc/net/tcp}

fail() {
    printf '{"place_entrypoint":"fail","code":%s,"detail":"%s"}\n' "$1" "$2"
    exit "$1"
}

# PID 1 ignores a signal it has no trap for, so the trap comes first: a stop
# during the start counts too.
DAEMON_PID='' FORWARDER_PID=''
end_daemon() {
    # The end of PID 1 kills everything: the daemon gets up to 5 s first, and
    # goes before the way out, it may still have something to say.
    [ -n "$DAEMON_PID" ] || return 0
    kill -TERM "$DAEMON_PID" 2>/dev/null || true
    tries=0
    while alive "$DAEMON_PID" && [ "$tries" -lt 50 ]; do
        tries=$((tries + 1))
        sleep 0.1
    done
}
stop() {
    end_daemon
    [ -z "$FORWARDER_PID" ] || kill -TERM "$FORWARDER_PID" 2>/dev/null || true
    exit 143
}
trap stop TERM INT

# ── 1. The environment: nothing that must not be here, everything needed ────
# Names only, never a value.
for name in $(env | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p'); do
    case "$name" in
        INTERNAL_BOOTSTRAP_SECRET|GH_TOKEN|GITHUB_TOKEN|CLAUDE_CODE_OAUTH_TOKEN|MC_TOKEN*|ANTHROPIC_*)
            fail 21 "forbidden:$name" ;;
    esac
done
for name in MC_API_URL OPENAI_BASE_URL OPENAI_MODEL MC_AGENT_TOKEN; do
    eval "value=\${$name:-}"
    [ -n "$value" ] || fail 22 "missing:$name"
done
export OMP_DEFAULT_CWD="${OMP_DEFAULT_CWD:-/workspace}"
[ -d "$OMP_DEFAULT_CWD" ] || fail 22 "missing:$OMP_DEFAULT_CWD"
export MC_TOKEN="$MC_AGENT_TOKEN"   # the guard's placeholder, no real token

# ── 2. The way out ──────────────────────────────────────────────────────────
# A dead child stays a zombie until it is reaped, and `kill -0` succeeds on a
# zombie: read the process state instead.
alive() {
    state=$(sed -n 's/^.*) \(.\).*$/\1/p' "/proc/$1/stat" 2>/dev/null) || return 1
    [ -n "$state" ] && [ "$state" != Z ] && [ "$state" != X ]
}

forwarder_listening() {
    # 127.0.0.1:18080 in /proc/net/tcp is 0100007F:46A0, state 0A (LISTEN)
    grep -q " 0100007F:$(printf '%04X' "$FORWARDER_PORT") 00000000:0000 0A " "$LISTENING"
}

# -t 3600: half-close timeout = the longest model stream (as seal-entrypoint).
socat -t 3600 \
    "TCP-LISTEN:${FORWARDER_PORT},bind=127.0.0.1,reuseaddr,fork,max-children=${FORWARDER_MAX_CHILDREN}" \
    "UNIX-CONNECT:${RUN_DIR}/egress.sock" &
FORWARDER_PID=$!

tries=0
until forwarder_listening; do
    if ! alive "$FORWARDER_PID" || [ "$tries" -ge 50 ]; then
        kill "$FORWARDER_PID" 2>/dev/null || true
        fail 20 forwarder_not_listening
    fi
    tries=$((tries + 1))
    sleep 0.1
done

python3 "$BRIDGE_DIR/place_check.py" || {
    code=$?
    kill "$FORWARDER_PID" 2>/dev/null || true
    exit "$code"
}

HTTPS_PROXY="http://127.0.0.1:${FORWARDER_PORT}"
HTTP_PROXY=$HTTPS_PROXY https_proxy=$HTTPS_PROXY http_proxy=$HTTPS_PROXY
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost NODE_USE_ENV_PROXY=1
export HTTPS_PROXY HTTP_PROXY https_proxy http_proxy NO_PROXY no_proxy NODE_USE_ENV_PROXY

# ── 3. GitHub, only when its key is mounted ─────────────────────────────────
# Git reads the key from the mount each time, and only for github.com: without
# the host, any server that asks for a password would get it.
if [ -f "$GITHUB_KEY" ]; then
    git config --global credential.https://github.com.helper \
        "!f() { [ \"\$1\" = get ] && echo username=oauth && echo \"password=\$(cat '$GITHUB_KEY')\"; }; f"
fi

# ── 4. omp's configuration, as the fleet entrypoint writes it ───────────────
export PYTHONPATH="$BRIDGE_DIR${PYTHONPATH:+:$PYTHONPATH}"
export OMP_PROFILE="${OMP_PROFILE:-mc-agent}"
export OMP_HOME="${OMP_HOME:-${HOME}/.omp}"
export OMP_ENV_FILE="${OMP_HOME}/omp.env"
mkdir -p "$OMP_HOME"
# The chat's model and its runtime's values, fresh at every start (P6): a
# start from off keeps the environment of the container as it was made, and
# a model change must not cost a renewal. MC answers through the guard; no
# answer in a few seconds: the values of the last start, else the
# environment. Data only: fixed names, values checked there and taken here
# by name, never sourced; an empty number is "not set for this runtime".
take() {
    if [ -n "$2" ]; then export "$1=$2"; else unset "$1"; fi
}
settings=$(python3 "$BRIDGE_DIR/place_settings.py" --last "$OMP_HOME/place-settings.json") || settings=''
while IFS= read -r line; do
    case "$line" in
        OPENAI_MODEL=?*) take OPENAI_MODEL "${line#*=}" ;;
        OMP_CONTEXT_WINDOW=*) take OMP_CONTEXT_WINDOW "${line#*=}" ;;
        OMP_MAX_TOKENS=*) take OMP_MAX_TOKENS "${line#*=}" ;;
        OMP_THINKING_BUDGET=*) take OMP_THINKING_BUDGET "${line#*=}" ;;
        OMP_MODEL_INPUT=?*) take OMP_MODEL_INPUT "${line#*=}" ;;
    esac
done <<SETTINGS
$settings
SETTINGS
"$BRIDGE_DIR/render-omp-config.sh" --no-bootstrap
set -a
# shellcheck disable=SC1090
. "$OMP_ENV_FILE"
set +a
for setting in "startup.setupWizard false" "setupVersion 1" "skills.enableClaudeUser true"; do
    # shellcheck disable=SC2086
    omp config set $setting >/dev/null 2>&1 || echo "[place] WARN: omp config set $setting failed"
done

# ── 5. The chat daemon, watched together with the forwarder ─────────────────
python3 "$BRIDGE_DIR/acp_chat.py" --serve &
DAEMON_PID=$!

while :; do
    if ! alive "$DAEMON_PID"; then
        code=0
        wait "$DAEMON_PID" || code=$?
        kill -TERM "$FORWARDER_PID" 2>/dev/null || true
        exit "$code"
    fi
    if ! alive "$FORWARDER_PID"; then
        end_daemon
        fail 20 forwarder_died
    fi
    sleep 1
done
