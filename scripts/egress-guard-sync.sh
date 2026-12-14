#!/bin/sh
# egress-guard-sync.sh — the drift step of ADR-114 §2.
#
# The egress guard runs from the backend image but lives in the fleet file;
# deploying a new backend image does not recreate it. This step runs right
# after the fleet file is applied (scripts/start-all.sh step 3) and recreates
# the guard when its image id differs from the running backend's. Until then
# the profile-hash check decides per workload (§7).
#
# No guard container (no sealed workload declared) → nothing to do.
# Backend not running → no decision, the guard is left as it is.
# Run from the repository root.
set -eu

GUARD_CONTAINER=mc-egress-guard
GUARD_SERVICE=egress-guard
# The live stack is compose project "mission-control" and is operated from a
# deploy worktree whose directory name differs: without -p compose would
# derive the project from the directory and look at the wrong one.
PROJECT=${MC_COMPOSE_PROJECT:-mission-control}

guard_image=$(docker inspect -f '{{.Image}}' "$GUARD_CONTAINER" 2>/dev/null) || {
    echo "egress guard: none (no sealed workload) — nothing to do"
    exit 0
}
backend_id=$(docker compose -p "$PROJECT" ps -q backend 2>/dev/null | head -n 1)
if [ -z "$backend_id" ]; then
    echo "egress guard: backend not running — left as it is"
    exit 0
fi
backend_image=$(docker inspect -f '{{.Image}}' "$backend_id")

if [ "$guard_image" = "$backend_image" ]; then
    echo "egress guard: same image as the backend"
    exit 0
fi

echo "egress guard: image differs from the backend's — recreating"
docker compose -p "$PROJECT" -f docker-compose.yml -f docker/docker-compose.agents.yml \
    --env-file .env --env-file docker/.env.agents \
    up -d --no-deps --force-recreate "$GUARD_SERVICE"
