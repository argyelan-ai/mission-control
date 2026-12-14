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

guard_image=$(docker inspect -f '{{.Image}}' "$GUARD_CONTAINER" 2>/dev/null) || {
    echo "egress guard: none (no sealed workload) — nothing to do"
    exit 0
}
backend_id=$(docker compose ps -q backend 2>/dev/null | head -n 1)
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
docker compose -f docker-compose.yml -f docker/docker-compose.agents.yml \
    --env-file .env --env-file docker/.env.agents \
    up -d --no-deps --force-recreate "$GUARD_SERVICE"
