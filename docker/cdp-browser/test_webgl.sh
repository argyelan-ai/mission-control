#!/usr/bin/env bash
# Runtime test for the shared agent browser (cdp-browser): WebGL must work and
# must SURVIVE GPU-process crashes, and healthchecks must not leave zombies.
#
# Incident 2026-10-02: an agent built a WebGL scene and could never see it —
# the long-running cdp-browser had lost WebGL for good. Its log showed 63 x
# "GPU process exited unexpectedly: exit_code=9"; Chromium stops restarting
# the GPU process after 3 crashes and then reports getContext('webgl') = null
# until the browser restarts. `--disable-gpu-process-crash-limit` removes that
# limit. Same container: 71 716 zombie `timeout` processes from the
# healthcheck (orphans re-parented to Chromium as PID 1, never reaped) — PIDs
# come out of the Docker VM's shared pid space, so that is a slow fork bomb
# for every container. `init: true` puts a reaper in front.
#
# The flags and the init setting are read from docker-compose.yml, so this
# tests the configuration that actually ships, not a copy of it.
#
# Usage: test_webgl.sh [image] [compose-file]
# Sabotage knobs (prove the test can fail):
#   CDP_TEST_DROP_FLAG=--disable-gpu-process-crash-limit   remove one flag
#   CDP_TEST_NO_INIT=1                                     run without init
set -euo pipefail

IMAGE="${1:-mc-cdp-browser-test}"
COMPOSE="${2:-docker-compose.yml}"
HERE="$(cd "$(dirname "$0")" && pwd)"
NAME="cdp-webgl-test-$$"
GPU_KILLS=4   # one more than Chromium's default crash limit (3)

read_compose() {
  python3 - "$COMPOSE" "$1" <<'PY'
import sys, yaml
svc = yaml.safe_load(open(sys.argv[1]))["services"]["cdp-browser"]
if sys.argv[2] == "init":
    print("1" if svc.get("init") is True else "0")
else:
    print("\n".join(a for a in svc["command"] if a != "about:blank"))
PY
}

# while-read instead of mapfile: also runs on macOS' bash 3.2
FLAGS=()
while IFS= read -r f; do
  [ -n "$f" ] && [ "$f" != "${CDP_TEST_DROP_FLAG:-}" ] && FLAGS+=("$f")
done < <(read_compose flags)
INIT_ARG=()
if [ "$(read_compose init)" = "1" ] && [ -z "${CDP_TEST_NO_INIT:-}" ]; then
  INIT_ARG=(--init)
fi

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

fail() { echo "FAIL: $*" >&2; docker logs "$NAME" 2>&1 | grep -v -e 'bus.cc' -e 'GPU stall' | tail -10 >&2 || true; exit 1; }

docker run -d --name "$NAME" ${INIT_ARG[@]+"${INIT_ARG[@]}"} \
  -v "$HERE/webgl-probe.html:/probe/webgl-probe.html:ro" \
  "$IMAGE" "${FLAGS[@]}" about:blank >/dev/null

# DevTools HTTP over the browser's unix socket: from inside the container that
# is the only door (cdp-gateway refuses its own host).
cdp() { # METHOD PATH
  docker exec "$NAME" python3 -c '
import http.client, socket, sys
c = http.client.HTTPConnection("127.0.0.1")
c.sock = socket.socket(socket.AF_UNIX)
c.sock.connect("/tmp/agent-browser/devtools.sock")
c.request(sys.argv[1], sys.argv[2])
r = c.getresponse()
print(r.read().decode())
sys.exit(r.status != 200)' "$1" "$2" 2>/dev/null
}

for _ in $(seq 1 30); do cdp GET /json/version >/dev/null && break; sleep 1; done
cdp GET /json/version >/dev/null || fail "CDP endpoint never came up"

# Open the probe page, then read the result from its title.
probe() {
  local id title=""
  id=$(cdp PUT "/json/new?file:///probe/webgl-probe.html" | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])') \
    || fail "could not open the probe page"
  for _ in $(seq 1 20); do
    title=$(cdp GET /json/list | python3 -c '
import json, sys
print(*(t["title"] for t in json.load(sys.stdin) if t["id"] == sys.argv[1] and t["title"].startswith("WEBGL=")))' "$id" || true)
    [ -n "$title" ] && break; sleep 0.5
  done
  # close the probe tab again so the next probe reads a fresh title
  cdp GET "/json/close/$id" >/dev/null || true
  echo "$title"
}

expect_webgl() {
  local got; got=$(probe)
  echo "  $1: $got"
  [ "$got" = "WEBGL=1 TRI=0,255,0,255 BG=255,0,0,255" ] || fail "$1: WebGL not rendering (got '${got:-nothing}')"
}

echo "cdp-browser WebGL test (image $IMAGE, init=${INIT_ARG[*]+${INIT_ARG[*]}})"
expect_webgl "fresh browser"

for i in $(seq 1 "$GPU_KILLS"); do
  docker exec -u root "$NAME" pkill -9 -f 'type=gpu-process' || true
  sleep 2
done
expect_webgl "after $GPU_KILLS GPU-process crashes"

for _ in 1 2 3 4 5; do docker exec "$NAME" /usr/local/bin/cdp-healthcheck.sh 2>/dev/null || fail "healthcheck red"; done
sleep 2   # let orphaned children exit
zombies=$(docker exec "$NAME" ps -o stat | grep -c '^Z' || true)
echo "  zombies after 5 healthchecks: $zombies"
[ "$zombies" -eq 0 ] || fail "$zombies zombie processes — nothing reaps healthcheck orphans (init: true missing?)"

echo "PASS"
