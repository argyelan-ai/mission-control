#!/bin/bash
# init-mc-deliverables-dirs.sh — creates ~/.mc/deliverables/{agent}/ for all
# Docker and host agents. Idempotent, no side effects for already
# existing dirs.
#
# Referenced by docker/docker-compose.agents.yml as the host mount target:
#   ${HOME}/.mc/deliverables/{slug}:/deliverables
#
# Important: MUST run before `docker compose up`, otherwise Docker creates the dirs
# as root (via bind-mount auto-creation) and the host user can no
# longer write into them. (ADR-023 ultrareview finding).
#
# ADR-022 (2026-04-21): BASE moved from ~/.mc-deliverables/ to ~/.mc/deliverables/
# — mirrors the new MC home layout.
set -euo pipefail

BASE="${HOME}/.mc/deliverables"
# Agent slugs that mount container-side. Planner + Neo (migration 0086)
# + Cody stay here as legacy entries so old deliverables do not
# become orphaned (read-only, no longer filled).
AGENTS=(
    boss
    davinci
    cody
    rex
    planner
    researcher
    deployer
    neo
    sparky
    shakespeare
    freecode
    tester
    henry
)

mkdir -p "$BASE"
for a in "${AGENTS[@]}"; do
    d="$BASE/$a"
    if [ ! -d "$d" ]; then
        mkdir -p "$d"
        echo "created: $d"
    else
        echo "exists:  $d"
    fi
done

# Preflight: scan /workspace-ref source for accidentally-committed secrets
# (ADR-023 ultrareview — reviewer concern). Warn the operator if any real .env files
# live inside ~/Workspace/Projects/, since that tree is ro-mounted into 6
# agents as /workspace-ref.
REF_DIR="${HOME}/Workspace/Projects"
if [ -d "$REF_DIR" ]; then
    # Only match real secret files, not .env.example / .env.template
    leaks=$(find "$REF_DIR" -maxdepth 4 -type f \
        \( -name ".env" -o -name ".env.local" -o -name ".env.production" \
           -o -name "*.pem" -o -name "*.key" -o -name "credentials.json" \) 2>/dev/null || true)
    if [ -n "$leaks" ]; then
        echo
        echo "⚠️  WARNING: sensitive files found under $REF_DIR:"
        echo "$leaks" | sed 's/^/   /'
        echo "   These become visible to 6 agents via /workspace-ref:ro."
        echo "   Please move them to ~/.mc/secrets/ or protect them via .gitignore."
    fi
fi

echo
echo "done — $BASE"
