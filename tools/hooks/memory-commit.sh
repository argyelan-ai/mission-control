#!/bin/bash
# Stop hook: commit memory changes automatically
# Runs after every Claude reply — commits changed memory files without interaction

# Claude Code project-slug for $HOME is the path with "/" replaced by "-"
MEMORY_DIR="$HOME/.claude/projects/$(echo "$HOME" | tr '/' '-')/memory"

cd "$MEMORY_DIR" 2>/dev/null || exit 0

# Only if a git repo and changes are present
git rev-parse --git-dir &>/dev/null || exit 0
git diff --quiet && git diff --cached --quiet && exit 0

# Stage untracked + changed files (.md files only)
git add *.md 2>/dev/null

# Commit if something is staged
if ! git diff --cached --quiet; then
    git commit -m "auto: memory update $(date '+%Y-%m-%d %H:%M')" --no-gpg-sign -q 2>/dev/null
fi
