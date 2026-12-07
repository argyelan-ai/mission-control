#!/bin/bash
# rotate-gateway-logs.sh
#
# Truncates OpenClaw Gateway logs safely while the daemon is running.
# openclaw-gateway holds the log files with open FDs — we cannot
# delete or rename them (otherwise the daemon writes into the old
# file without a path). Instead: empty the content via `: > file`. The
# daemon keeps writing to the same inode, just from byte 0.
#
# Optional: the last N lines are copied to a dated backup
# beforehand so fresh errors remain for debugging.
#
# Usage:
#   ./scripts/rotate-gateway-logs.sh            # truncate, keep last 500 lines as backup
#   ./scripts/rotate-gateway-logs.sh 1000       # keep last 1000 lines
#   ./scripts/rotate-gateway-logs.sh 0          # truncate without backup
#
# Install as a daily cron via `crontab -e`:
#   0 4 * * * ${HOME}/Workspace/Projects/mission-control/scripts/rotate-gateway-logs.sh

set -euo pipefail

LOG_DIR="${HOME}/.openclaw/logs"
BACKUP_LINES="${1:-500}"

if [ ! -d "$LOG_DIR" ]; then
    echo "ERROR: $LOG_DIR not found" >&2
    exit 1
fi

TIMESTAMP=$(date +%Y%m%d-%H%M%S)

for f in gateway.log gateway.err.log; do
    file="$LOG_DIR/$f"
    if [ ! -f "$file" ]; then
        continue
    fi

    size_before=$(du -h "$file" | awk '{print $1}')

    # Backup of the last N lines (if BACKUP_LINES > 0)
    if [ "$BACKUP_LINES" -gt 0 ]; then
        backup="$LOG_DIR/${f%.log}.${TIMESTAMP}.tail.log"
        tail -n "$BACKUP_LINES" "$file" > "$backup" 2>/dev/null || true
        echo "  backup: $backup ($(du -h "$backup" 2>/dev/null | awk '{print $1}'))"
    fi

    # In-place truncate — resets the open FD to byte 0
    : > "$file"
    echo "  truncated: $f ($size_before → 0B)"
done

# Delete older backups (> 7 days)
find "$LOG_DIR" -name "gateway*.tail.log" -mtime +7 -delete 2>/dev/null || true

echo "Done."
