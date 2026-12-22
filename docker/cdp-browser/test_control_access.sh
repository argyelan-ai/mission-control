#!/usr/bin/env bash
# Runtime test: who can control the agent browser? Another container can,
# through cdp-gateway on :9300; a page rendered IN the browser cannot, and
# Chromium itself listens on no port. Real image, flags from docker-compose.yml.
#
# Usage: test_control_access.sh [image] [compose-file]
set -euo pipefail

IMAGE="${1:-mc-cdp-browser-test}"
COMPOSE="${2:-docker-compose.yml}"
NAME="cdp-access-test-$$"

FLAGS=()
while IFS= read -r f; do FLAGS+=("$f"); done < <(python3 -c '
import sys, yaml
print("\n".join(yaml.safe_load(open(sys.argv[1]))["services"]["cdp-browser"]["command"]))' "$COMPOSE")

trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
fail() { echo "FAIL: $*" >&2; docker logs "$NAME" 2>&1 | grep -v -e bus.cc -e object_proxy | tail -10 >&2 || true; exit 1; }

# A flag that asks for a debug port must not bring one back.
docker run -d --init --name "$NAME" "$IMAGE" "${FLAGS[@]}" \
  --remote-debugging-port=9222 "--remote-allow-origins=*" >/dev/null
for _ in $(seq 1 30); do docker exec "$NAME" cdp-healthcheck.sh 2>/dev/null && break; sleep 1; done
docker exec "$NAME" cdp-healthcheck.sh || fail "browser never became healthy"
IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$NAME")

# 127.0.0.11 is Docker's own DNS on user-defined networks.
listeners=$(docker exec "$NAME" python3 -c '
rows = [l.split() for f in ("/proc/net/tcp", "/proc/net/tcp6") for l in open(f).readlines()[1:]]
print(*sorted({int(r[1].split(":")[1], 16) for r in rows if r[3] == "0A" and not r[1].startswith("0B00007F")}))')
[ "$listeners" = 9300 ] || fail "listening ports: '$listeners', expected only 9300"
echo "  only cdp-gateway listens (9300)"

docker run --rm -i --entrypoint python3 "$IMAGE" - "$IP" <<'PY' || fail "access rules broken"
import asyncio, json, sys, urllib.request, websockets

ip = sys.argv[1]

async def main():
    version = json.load(urllib.request.urlopen(f"http://{ip}:9300/json/version", timeout=10))
    async with websockets.connect(version["webSocketDebuggerUrl"], max_size=None) as ws:
        async def call(i, method, params, session=None):
            await ws.send(json.dumps({"id": i, "method": method, "params": params, **({"sessionId": session} if session else {})}))
            while True:
                reply = json.loads(await asyncio.wait_for(ws.recv(), 15))
                if reply.get("id") == i:
                    return reply["result"]
        print("  another container controls the browser:", version["Browser"])
        # The page stands ON the gateway's address, so no cross-origin rule
        # hides an answer from it: what it reads is what the gateway gave.
        n = 0
        for host in ("127.0.0.1", "localhost", ip, "[::ffff:127.0.0.1]"):
            n += 10
            target = (await call(n, "Target.createTarget", {"url": f"http://{host}:9300/json/version"}))["targetId"]
            session = (await call(n + 1, "Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
            for _ in range(50):
                seen = (await call(n + 2, "Runtime.evaluate", {"returnByValue": True, "expression":
                        "location.host + ' ' + document.readyState + ' ' + document.body.innerText"}, session))["result"]["value"]
                if " complete " in seen and "9300" in seen:
                    break
                await asyncio.sleep(0.1)
            assert "not available from inside the browser" in seen, f"a page at {host} got: {seen[:200]}"
            opened = (await call(n + 3, "Runtime.evaluate", {"returnByValue": True, "awaitPromise": True, "expression":
                      "new Promise(r => { const w = new WebSocket(`ws://${location.host}/devtools/page/%s`);"
                      " w.onopen = () => r('open'); w.onerror = () => r('refused'); })" % target}, session))["result"]["value"]
            assert opened == "refused", f"a page at {host} opened a control connection"
            print(f"  a page at {host}: refused")

asyncio.run(main())
PY

echo "PASS"
