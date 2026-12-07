#!/bin/bash
# Preview UI: starts an isolated frontend preview on its own port.
# Uses a git worktree + npm dev. Backend/DB/Redis are shared with the main system.
#
# Usage: ./scripts/preview-ui.sh <branch> [port]
# Example: ./scripts/preview-ui.sh feature/new-dashboard 3001

set -euo pipefail

BRANCH="${1:?Usage: preview-ui.sh <branch> [port]}"
PORT="${2:-3001}"
SLUG=$(echo "$BRANCH" | sed 's|/|-|g' | tr '[:upper:]' '[:lower:]')
WORKTREE="${MC_PREVIEW_ROOT:-$HOME/.mc/previews}/mc-preview-${SLUG}"  # not /tmp: macOS deletes it

echo "=== MC Preview UI ==="
echo "Branch:   $BRANCH"
echo "Port:     $PORT"
echo "Worktree: $WORKTREE"
echo ""

# 1. Create the worktree
if [ -d "$WORKTREE" ]; then
    echo "Worktree already exists: $WORKTREE"
    echo "Use: ./scripts/preview-ui-cleanup.sh $BRANCH"
    exit 1
fi

git worktree add "$WORKTREE" "$BRANCH"
echo "Worktree created."

# 2. Install dependencies
cd "$WORKTREE/frontend"
npm install --silent 2>/dev/null
echo "Dependencies installed."

# 3. Start the dev server
echo ""
echo "Starting preview on http://localhost:${PORT}"
echo "Stop: Ctrl+C, then ./scripts/preview-ui-cleanup.sh $BRANCH"
echo ""

# Point the API URL at Caddy/backend (the preview runs on its own port,
# needs an absolute path to the backend — not relative paths).
NEXT_PUBLIC_API_URL=http://localhost npx next dev -p "$PORT"
