#!/usr/bin/env bash
# Sabotage tests for docker/cdp-browser/healthcheck.sh: green only for a 200
# from the gateway, red (and in time) for everything else. That /mc/health
# itself goes red when the browser stops answering is covered by
# gateway/test_agent_browser.py. Wired into CI ("Docker Build Check"), run
# inside the cdp-browser image, so it uses the wget/timeout it ships with.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HEALTHCHECK="${HEALTHCHECK_BIN:-$HERE/healthcheck.sh}"

fail() { echo "FAIL: $1" >&2; exit 1; }

# run_case NAME STATUS|hang|dead EXPECTED(green|red) MAX_SECONDS
run_case() {
    local name="$1" mode="$2" expected="$3" max_seconds="$4" port pid="" rc start elapsed got
    port=$((10000 + (RANDOM % 20000)))
    if [ "$mode" != dead ]; then
        python3 - "$port" "$mode" >/dev/null 2>&1 <<'PY' &
import http.server, sys, time
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if sys.argv[2] == "hang":
            time.sleep(60)
        ok = self.path == "/mc/health"
        self.send_response(int(sys.argv[2]) if ok else 404); self.end_headers(); self.wfile.write(b"x")
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
        pid=$!
        for _ in $(seq 1 50); do (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null && break; sleep 0.1; done
    fi
    start=$(date +%s); rc=0
    GATEWAY_PORT="$port" sh "$HEALTHCHECK" 2>/dev/null || rc=$?
    elapsed=$(($(date +%s) - start))
    if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
    got=red; [ "$rc" -eq 0 ] && got=green
    [ "$got" = "$expected" ] || fail "$name: expected $expected, got $got (exit $rc)"
    [ "$elapsed" -le "$max_seconds" ] || fail "$name: took ${elapsed}s, expected <= ${max_seconds}s"
    echo "PASS: $name ($got, ${elapsed}s)"
}

run_case "browser answers" 200 green 3
run_case "browser does not answer" 503 red 3
run_case "gateway hangs" hang red 9
run_case "gateway is gone" dead red 3
