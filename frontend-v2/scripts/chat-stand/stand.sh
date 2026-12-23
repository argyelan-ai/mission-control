#!/bin/sh
# A throwaway stand: the real backend of this checkout, the real chat daemon and
# the real omp, with a scripted model. The new chat view talks to it instead of
# to scripts/chat-dev/server.mjs.
#
#   scripts/chat-stand/stand.sh up      starts it, writes <folder>/stand.json
#                                       (not on a busy or full machine: CHAT_STAND_MAX_LOAD, CHAT_STAND_MIN_GB)
#   scripts/chat-stand/stand.sh down    removes every trace
#   scripts/chat-stand/stand.sh chat          a new chat, as JSON
#   scripts/chat-stand/stand.sh heard <chat>  how many messages omp itself wrote down
#   scripts/chat-stand/stand.sh long <chat> <turns> <from> [<gap>]  makes that chat long, out of a recorded turn
#   scripts/chat-stand/stand.sh handover <chat>  hands it over to the core with the real command
#   scripts/chat-stand/stand.sh logs | psql <sql> | box <kill|daemon|state>
#
# With STAND_MODEL_URL and STAND_MODEL_NAME a real OpenAI-compatible model answers in
# place of the scripted one (STAND_MODEL_KEY and STAND_MODEL_CONTEXT if it needs them).
# Then the click paths that need a scene are left out, and those "with a real model" run.
#
# Everything has the prefix below, its own closed network (no internet, no LAN,
# no Docker socket) and limits. Only one port is open, on 127.0.0.1.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
# Another checkout can give the backend and the daemon.
REPO=${CHAT_STAND_REPO:-$(cd "$HERE/../../.." && pwd)}
NAME=${CHAT_STAND:-chatstand}
PORT=${CHAT_STAND_PORT:-18100}
OUT=${CHAT_STAND_OUT:-${TMPDIR:-/tmp}/$NAME}
BACKEND=${CHAT_STAND_BACKEND:-ghcr.io/argyelan-ai/mc-backend:latest}
OMP=${CHAT_STAND_OMP:-mc-omp-agent:latest}
LIMITS="--pids-limit 300 --security-opt no-new-privileges --label chatstand=$NAME"

down() {
    docker ps -aq --filter "label=chatstand=$NAME" | xargs docker rm -f -v >/dev/null 2>&1 || true
    docker network rm "$NAME-in" "$NAME-out" >/dev/null 2>&1 || true
    docker volume rm "$NAME-shared" >/dev/null 2>&1 || true
    rm -rf "$OUT"
}

until_ok() { # what, seconds, command…
    what=$1 left=$2; shift 2
    until "$@" >/dev/null 2>&1; do
        [ -z "$(docker ps -aq --filter "label=chatstand=$NAME" --filter status=exited)" ] || { echo "stand: a container ended while waiting for $what" >&2; exit 1; }
        left=$((left - 1)); [ "$left" -gt 0 ] || { echo "stand: $what did not come up" >&2; exit 1; }
        sleep 1
    done
}

python_in() { # name, more docker flags…, -- command…
    name=$1; shift
    flags=""
    while [ "$1" != -- ]; do flags="$flags $1"; shift; done; shift
    # shellcheck disable=SC2086
    docker run $LIMITS --name "$NAME-$name" $flags --network "$NAME-in" --user 1000:1000 \
        --add-host host.docker.internal:127.0.0.1 --tmpfs /tmp:size=64m,mode=1777 \
        -v "$REPO/backend/app:/app/app:ro" -v "$REPO/backend/alembic:/app/alembic:ro" \
        -v "$REPO/docker/omp-bridge:/bridge:ro" -v "$HERE:/stand:ro" -v "$HERE/docker:/usr/local/bin/docker:ro" \
        -v "$NAME-shared:/shared" --env-file "$OUT/env" --workdir /app "$BACKEND" "$@"
}

# Eight containers and an agent on a machine that is busy already slow down
# everything else on it, and the checks fail for no reason of their own.
room() {
    load=$( (cat /proc/loadavg 2>/dev/null || sysctl -n vm.loadavg | tr -d '{}') | awk '{ print ($1 > $2) ? $1 : $2 }')
    free=$(df -Pk "$HERE" | awk 'NR == 2 { print int($4 / 1048576) }')
    if ! awk "BEGIN { exit !($load <= ${CHAT_STAND_MAX_LOAD:-12} && $free >= ${CHAT_STAND_MIN_GB:-20}) }"; then
        echo "stand: not started. Load $load (at most ${CHAT_STAND_MAX_LOAD:-12}), $free GB free (at least ${CHAT_STAND_MIN_GB:-20})" >&2
        exit 3
    fi
}

# Somebody else's server on this port would answer in the stand's name.
port_free() {
    python3 -c 'import socket, sys; s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", int(sys.argv[1])))' "$PORT" 2>/dev/null && return
    echo "stand: not started. Port $PORT is taken by another program (choose one with CHAT_STAND_PORT)" >&2
    exit 4
}

# A real model in place of the scripted one, only when its address is given. It is
# never written down here, and only the relay's container learns it.
real_model() {
    [ -n "${STAND_MODEL_URL:-}${STAND_MODEL_NAME:-}" ] || return 0
    case "${STAND_MODEL_URL:-}" in
    http://?*/* | https://?*/*) ;;
    *) echo "stand: not started. STAND_MODEL_URL has to be like http://host:port/v1" >&2; exit 5 ;;
    esac
    case "${STAND_MODEL_NAME:-}" in
    '' | *[!A-Za-z0-9._:/-]*) echo "stand: not started. STAND_MODEL_NAME is missing, or no name of a model" >&2; exit 5 ;;
    esac
    export STAND_MODEL_URL STAND_MODEL_NAME STAND_MODEL_KEY="${STAND_MODEL_KEY:-}"
}

up() {
    real_model
    room
    down
    port_free
    mkdir -p "$OUT"
    cat > "$OUT/env" <<ENV
PYTHONDONTWRITEBYTECODE=1
HOME=/shared/home
HOME_HOST=/shared/home
DATABASE_URL=postgresql+asyncpg://mc:stand@db:5432/mission_control
REDIS_URL=redis://redis:6379/0
AUTH_MODE=local
LOCAL_AUTH_TOKEN=stand-local-token
JWT_SECRET_KEY=stand-$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
SECRETS_ENCRYPTION_KEY=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n' | cut -c1-64)
ENABLE_BACKGROUND_SERVICES=false
MC_SEALED_WATCH=0
CHAT_RECORD_ENABLED=true
CHAT_CORE_MODE=on
OMP_ACP_CHAT_JOURNAL=1
STAND_OWN_HANDOVER=${CHAT_STAND_HANDOVER:-0}
ENV
    docker network create --internal "$NAME-in" >/dev/null
    docker network create "$NAME-out" >/dev/null
    docker volume create --driver local --opt type=tmpfs --opt device=tmpfs --opt o=size=256m,mode=1777 "$NAME-shared" >/dev/null
    # shellcheck disable=SC2086
    docker run -d $LIMITS --name "$NAME-db" --network "$NAME-in" --network-alias db --memory 512m \
        --tmpfs /var/lib/postgresql/data:size=512m -e POSTGRES_USER=mc -e POSTGRES_PASSWORD=stand \
        -e POSTGRES_DB=mission_control postgres:16-alpine -c fsync=off >/dev/null
    # shellcheck disable=SC2086
    docker run -d $LIMITS --name "$NAME-redis" --network "$NAME-in" --network-alias redis --memory 96m \
        redis:7-alpine redis-server --save '' --maxmemory 64mb >/dev/null

    # The agent: the omp image, its chat daemon from this checkout. It reaches the backend only.
    # shellcheck disable=SC2086
    docker run -d $LIMITS --name "$NAME-box" --network "$NAME-in" --memory 2500m --user 1000:1000 --read-only \
        --tmpfs /tmp:size=128m,exec,mode=1777 --tmpfs /workspace:size=32m,mode=1777 \
        -v "$NAME-shared:/shared" -v "$HERE:/stand:ro" -v "$REPO/docker/omp-bridge:/src:ro" \
        ${STAND_MODEL_NAME:+-e STAND_MODEL_NAME} ${STAND_MODEL_CONTEXT:+-e STAND_MODEL_CONTEXT} \
        --entrypoint sh "$OMP" -c 'sh /stand/box.sh setup && exec sleep infinity' >/dev/null
    until_ok "the agent's folder" 20 docker exec "$NAME-box" test -d /shared/home/.mc/agents/stand/omp-sessions
    docker exec -i "$NAME-box" sh -c 'cat > /tmp/texts.json' < "${CHAT_STAND_TEXTS:-$HERE/../chat-dev/texts.json}"
    if [ -n "${STAND_MODEL_URL:-}" ]; then
        # The box has no way out: this one has, and passes on to that one address.
        docker run -d --label "chatstand=$NAME" --name "$NAME-model" --memory 128m --pids-limit 60 --read-only --cap-drop ALL \
            --security-opt no-new-privileges --network "$NAME-out" --user 1000:1000 -e STAND_MODEL_URL -e STAND_MODEL_NAME -e STAND_MODEL_KEY \
            -v "$HERE:/stand:ro" --entrypoint python3 "$BACKEND" -u /stand/relay.py >/dev/null
        docker network connect --alias model "$NAME-in" "$NAME-model"
        until_ok "the model" 20 docker exec "$NAME-box" python3 -c 'import urllib.request; urllib.request.urlopen("http://model:8000/v1/models", timeout=8).read()'
    else
        docker exec -d "$NAME-box" sh /stand/box.sh model
    fi

    until_ok "the database" 40 docker exec "$NAME-db" pg_isready -U mc -d mission_control -h 127.0.0.1
    python_in backend -d --memory 1g --network-alias backend -- uvicorn app.main:app --host 0.0.0.0 --port 8000 >/dev/null
    docker run -d --label "chatstand=$NAME" --name "$NAME-gate" --memory 64m --pids-limit 50 --network "$NAME-out" \
        -p "127.0.0.1:$PORT:8000" --user 1000:1000 -v "$HERE:/stand:ro" --entrypoint python3 "$BACKEND" \
        /stand/gate.py backend 8000 >/dev/null
    docker network connect "$NAME-in" "$NAME-gate"
    until_ok "the backend" 180 curl -sf -m 3 "http://127.0.0.1:$PORT/health"
    # shellcheck disable=SC2086
    python_in seed --rm --memory 512m ${STAND_MODEL_NAME:+-e STAND_MODEL_NAME} -e MC_SKIP_MIGRATIONS=1 -e PYTHONPATH=/app -- python3 /stand/seed.py > "$OUT/seed.out"
    tail -1 "$OUT/seed.out" > "$OUT/stand.json"
    # It asks the backend with its own token before it opens a further chat.
    docker exec -d "$NAME-box" sh /stand/box.sh daemon
    until_ok "the chat daemon" 60 docker exec "$NAME-box" sh /stand/box.sh ready
    python_in ingester -d --memory 512m -e MC_SKIP_MIGRATIONS=1 -e PYTHONPATH=/app -- python3 /stand/ingester.py >/dev/null
    echo "stand: http://127.0.0.1:$PORT  $OUT/stand.json"
}

case "${1:-}" in
up) # Not `up || …`: that would switch `set -e` off in all of it, and a step that failed would be passed over.
    trap 'if docker inspect "$NAME-backend" >/dev/null 2>&1; then docker logs --tail 40 "$NAME-backend" 2>&1; fi' EXIT
    up
    trap - EXIT ;;
down) down ;;
chat)
    said() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$OUT/stand.json" "$1"; }
    curl -sf -m 20 -X POST "http://127.0.0.1:$PORT/api/v1/chat-record/chats" -H "Authorization: Bearer $(said token)" \
        -H 'Content-Type: application/json' -d "{\"agentId\": \"$(said agent)\"}" | python3 -c 'import json,sys; print(json.dumps({"chat": json.load(sys.stdin)["id"]}))' ;;
heard) docker exec "$NAME-box" sh /stand/box.sh heard "${2:-}" ;;
logs) for c in backend ingester; do echo "== $c"; docker logs --tail "${2:-40}" "$NAME-$c" 2>&1; done; docker exec "$NAME-box" tail -20 /tmp/daemon.log ;;
psql) docker exec "$NAME-db" psql -U mc -d mission_control -At -c "$2" ;;
box) if [ "$2" = daemon ]; then docker exec -d "$NAME-box" sh /stand/box.sh daemon; else shift; docker exec "$NAME-box" sh /stand/box.sh "$@"; fi ;;
handover) docker exec -e MC_SKIP_MIGRATIONS=1 -e PYTHONPATH=/app "$NAME-backend" python -m app.services.chat_core.handover there "$2" ;;
long) # the recorded turn: of the chat <from>, which has just one
    from=$(docker exec "$NAME-db" psql -U mc -d mission_control -At -c "select native_session_id from chat_sessions where chat_id = '$4'")
    new=$(python3 -c 'import uuid; print(uuid.uuid4())')
    docker exec "$NAME-box" python3 /stand/long.py "$from" "$new" "$2" "$3" ${5:-}
    # Whose journal it is; everything in it comes from the ingester.
    docker exec "$NAME-db" psql -U mc -d mission_control -Atq -c "insert into chat_sessions (id, chat_id, native_session_id) values (gen_random_uuid(), '$2', '$new')" ;;
*) sed -n '2,17p' "$0"; exit 2 ;;
esac
