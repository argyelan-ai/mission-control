#!/bin/bash
# mc-gpu-mode.sh {boost|normal|eco|eco+|restore|status} — GPU clock cap (GB10).
#
# Why this exists: GB10 shuts down HARD under sustained load — no kernel
# panic, no log. The embedded controller cuts the power before the system
# can write anything. A clock cap fixes that. Generation depends on
# the memory bandwidth, NOT on the clock — throttling therefore costs almost
# nothing and saves a lot of power (own sweep 16.08.2026, 27B model,
# ONE box):
#
#   Level    Clock    Generation  Prefill    Watt avg °C max
#   boost    free     20.3 tok/s   36.5 s     59.5      87    (throttling occurs)
#   normal   2200     19.6         37.8       39.9      81
#   eco      2000     20.4         39.2       32.5      74    <- best operating point
#   eco+     1800     19.8         40.7       27.1      69
#
# The level is stored in /etc/mc-gpu-mode; gb10-clock-cap.service calls
# `restore` at boot so the cap survives a restart.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). The sudoers rule allows the agent
# ONLY the four levels — `restore` and `status` are only called by root/systemd.
set -u
STATE=/etc/mc-gpu-mode
MODE="${1:-status}"
NVSMI=/usr/bin/nvidia-smi

if [ "$#" -gt 1 ]; then
  echo "rejected: at most one argument expected" >&2
  exit 2
fi
# Check the argument first, then the environment: an unknown mode is
# always exit 2, whether or not nvidia-smi is there.
case "$MODE" in
  boost|normal|eco|eco+|restore|status) ;;
  *) echo "Aufruf: $0 {boost|normal|eco|eco+|restore|status}" >&2; exit 2 ;;
esac
[ -x "$NVSMI" ] || { echo "nvidia-smi fehlt unter $NVSMI" >&2; exit 1; }

# If nvidia-smi fails, the level is NOT stored and the call
# ends with exit 1 — the agent then reports it as last_error, instead of
# /etc/mc-gpu-mode claiming something the GPU is not actually running.
apply() {
  if ! "$NVSMI" -lgc "0,$1" >/dev/null 2>&1; then
    echo "nvidia-smi -lgc 0,$1 failed" >&2
    return 1
  fi
}
release() {
  if ! "$NVSMI" -rgc >/dev/null 2>&1; then
    echo "nvidia-smi -rgc failed" >&2
    return 1
  fi
}

case "$MODE" in
  boost)  release       && echo boost  > "$STATE" || exit 1 ;;
  normal) apply 2200    && echo normal > "$STATE" || exit 1 ;;
  eco)    apply 2000    && echo eco    > "$STATE" || exit 1 ;;
  eco+)   apply 1800    && echo "eco+" > "$STATE" || exit 1 ;;
  restore)                                     # at boot: apply the stored level
          M=$(cat "$STATE" 2>/dev/null || echo eco)
          case "$M" in boost|normal|eco|eco+) ;; *) M=eco ;; esac
          exec "$0" "$M" ;;
  status) ;;
esac

GESPEICHERT=$(cat "$STATE" 2>/dev/null || echo "-")
IST=$("$NVSMI" --query-gpu=clocks.gr --format=csv,noheader 2>/dev/null)
WATT=$("$NVSMI" --query-gpu=power.draw --format=csv,noheader 2>/dev/null)
TEMP=$("$NVSMI" --query-gpu=temperature.gpu --format=csv,noheader 2>/dev/null)
echo "Modus: ${GESPEICHERT} | Takt: ${IST} | ${WATT} | ${TEMP} °C"
