#!/bin/bash
# latency-tune.sh — latency tuning for the TP cluster over the network:
# set PCIe ASPM to "performance" and block CPU deep sleep (deep C-states).
#
# The second part needs a HOLDER PROCESS: as long as someone
# keeps /dev/cpu_dma_latency open with the value 0, the CPU stays awake. If
# the process dies (or the box restarts), the setting falls back SILENTLY —
# that is why the agent checks the process (tag "cpu_dma_holder" in the
# command line) and not only the ASPM file.
#
# Idempotent: if both are already active, NOTHING is started again (exit 0).
# Otherwise every call would create another holder. If one
# of the two steps fails, the script ends with exit 1 and a message — the
# agent shows it as last_error.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). No undo script: a restart
# clears both.
set -u
ASPM=/sys/module/pcie_aspm/parameters/policy
DMA=/dev/cpu_dma_latency
HOLDER_TAG=cpu_dma_holder

if [ "$#" -ne 0 ]; then
  echo "rejected: no arguments expected" >&2
  exit 2
fi

holder_running() {
  # Pattern with a bracket so the pgrep call itself never matches itself.
  pgrep -f "cpu_dma_holde[r]" >/dev/null 2>&1
}

aspm_ok=0
if [ -w "$ASPM" ]; then
  if grep -q '\[performance\]' "$ASPM" 2>/dev/null; then
    aspm_ok=1
  elif echo performance > "$ASPM" 2>/dev/null; then
    aspm_ok=1
  fi
fi
if [ "$aspm_ok" -ne 1 ]; then
  echo "ASPM policy could not be set to performance ($ASPM)" >&2
  exit 1
fi

if ! holder_running; then
  if [ ! -w "$DMA" ]; then
    echo "$DMA not writable — C-state lock impossible" >&2
    exit 1
  fi
  # Holder: own session (setsid), no terminal, survives the end of this
  # script. The line "# cpu_dma_holder" in the Python code is the tag
  # that the agent and pgrep look for.
  setsid nohup python3 -c "
import struct, time
f = open('$DMA', 'wb', buffering=0)
f.write(struct.pack('i', 0))
# $HOLDER_TAG
while True: time.sleep(3600)
" > /dev/null 2>&1 < /dev/null &
  sleep 1
  if ! holder_running; then
    echo "Holder process ($HOLDER_TAG) did not start" >&2
    exit 1
  fi
fi

echo "ASPM: $(cat "$ASPM") | holder running"
