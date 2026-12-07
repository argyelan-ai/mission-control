#!/usr/bin/env bash
# Memory sampler for the Mission Control container leak analysis.
#
# Runs every 30min via launchd (~/Library/LaunchAgents/com.mc.memory-sampler.plist)
# and appends docker stats to ~/.mc/memory-samples.csv.
#
# Evaluate:
#   awk -F, '$2 ~ /mc-agent-rex/' ~/.mc/memory-samples.csv
#   → shows the RSS history of an agent over time
#
# Stop:
#   launchctl unload ~/Library/LaunchAgents/com.mc.memory-sampler.plist
#
# Created 2026-04-23 for the container memory leak investigation.

set -euo pipefail

SAMPLES_CSV="$HOME/.mc/memory-samples.csv"
TS=$(date '+%Y-%m-%dT%H:%M:%S')

# Write the header if the file is new
if [ ! -f "$SAMPLES_CSV" ]; then
  echo "timestamp,container,mem_used,mem_limit,mem_pct,cpu_pct" > "$SAMPLES_CSV"
fi

# docker stats --no-stream gives a snapshot
# Format: "NAME  MEM_USAGE/LIMIT  MEM%  CPU%"
# We parse that into CSV columns. Only mc-agent-* and mission-control-* containers.
PATH="/usr/local/bin:/usr/bin:/bin:$PATH"

/usr/local/bin/docker stats --no-stream --format '{{.Name}}|{{.MemUsage}}|{{.MemPerc}}|{{.CPUPerc}}' 2>/dev/null \
  | grep -E '^(mc-agent-|mission-control-|festive_)' \
  | while IFS='|' read -r name memusage mempct cpupct; do
      # memusage format: "178.6MiB / 6.769GiB" → split at " / "
      mem_used="${memusage% / *}"
      mem_limit="${memusage##* / }"
      # Normalise commas in numbers (if localised) to dots
      mem_used="${mem_used// /}"
      mem_limit="${mem_limit// /}"
      mempct="${mempct// /}"
      cpupct="${cpupct// /}"
      echo "$TS,$name,$mem_used,$mem_limit,$mempct,$cpupct" >> "$SAMPLES_CSV"
    done
