#!/bin/sh
# Real roundtrip healthcheck: cdp-gateway's /mc/health sends a command to
# Chromium (Target.getTargets, answered by the browser process, so one busy
# tab cannot turn it red) and is only green when the answer comes back.
#
# Incident 2026-09-13: the DevTools side of a container that had been running
# for 5 days was wedged while a plain HTTP probe stayed green, and every
# Playwright call hung for its full 30s timeout.
#
# The gateway gives the browser 5s (_HEALTH_DEADLINE). 8s here cover that with
# margin and stay inside Docker's own 10s healthcheck timeout. A dead gateway
# is a dead browser: nothing else leads to it.
exec timeout 8 wget -qO /dev/null "http://127.0.0.1:${GATEWAY_PORT:-9300}/mc/health"
