#!/bin/bash
# start-all.sh — starts core services + agent containers in the right order.
#
# Why a script:
#   docker-compose.agents.yml needs --env-file docker/.env.agents for the
#   MC_TOKEN_* variables. But --env-file REPLACES the default .env — then
#   REDIS_PASSWORD is missing and Redis crashes. Hence: core first (with .env),
#   then agents (with both env files).
#
# Usage:
#   ./scripts/start-all.sh          # start everything
#   ./scripts/start-all.sh --build  # with backend rebuild

set -euo pipefail
cd "$(dirname "$0")/.."

BUILD_FLAG=""
if [ "${1:-}" = "--build" ]; then
    BUILD_FLAG="--build"
    # Preflight ONLY when something is really built. Without --build this is a pure
    # `up -d`: no new images are created, and a refusal would be
    # an invented block of a zero build.
    . ./docker/shared/disk-preflight.sh
    mc_disk_preflight
fi

echo "=== MC Start ==="

# 1. Core: DB, Redis, Backend, Qdrant, Caddy
echo "  [1/2] Core services..."
docker compose up -d $BUILD_FLAG 2>&1 | grep -E "Started|Healthy|Error" | sed 's/^/    /'

# Cache cleanup only if something was really built above — and only after a
# successful `up` (set -e aborts before that, a failure does not reach this
# line). The layer cache of a failed build is thereby kept
# for the retry.
if [ -n "$BUILD_FLAG" ]; then
    mc_build_cache_cleanup
fi

# Wait until the backend is healthy (depends on DB + Redis)
# `timeout` does not exist by default on macOS — native bash loop:
echo "    Waiting for backend..."
DEADLINE=$(($(date +%s) + 30))
until docker compose ps backend --format "{{.Health}}" 2>/dev/null | grep -q healthy; do
    if [ $(date +%s) -ge $DEADLINE ]; then
        echo "    Backend not healthy after 30s — logs:"
        docker compose logs backend --tail=10
        exit 1
    fi
    sleep 1
done

# 1c. Make sure the own agents file exists (fresh clone).
# docker/docker-compose.agents.yml is NOT under version control: it
# is updated at runtime and describes the own fleet
# (agent names, project bindings, mount paths). The empty
# template is shipped; from here on the copy belongs to the operator. If the template is missing too,
# the script aborts here — step 3 below would otherwise die with a raw
# compose error that overrides the helpful message.
bash scripts/ensure-agents-yml.sh | sed 's/^/  [1c]  /'

# 2. Generate agent tokens from the vault (if present)
ENV_AGENTS="docker/.env.agents"
GENERATED=$(docker compose exec -T -u mcuser backend python3 -c "
import asyncio
import re
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from app.database import engine
from app.models.secret import Secret
from app.services.encryption import safe_decrypt

async def gen():
    async with AsyncSession(engine) as session:
        # mc-sealed (ADR-110 PR 5): a sealed place's token — the same
        # MC_TOKEN_<SLUG> line, read only by the egress guard's environment.
        # Left out here, this regeneration would drop it and the guard
        # would come up without the place's credential.
        result = await session.exec(select(Secret).where(Secret.provider.in_(('mc-agent', 'mc-sealed'))))
        lines = []
        for s in result.all():
            # Sanitize to a valid shell env-var name and align with the
            # compose renderer's key (slug.upper().replace('-', '_')). The
            # vault key is mc_token_{slug} (dash-form, e.g.
            # 'mc_token_host-testpilot') since the slug migration (0152);
            # sanitizing hyphens → underscores yields MC_TOKEN_HOST_TESTPILOT,
            # matching compose's \${MC_TOKEN_HOST_TESTPILOT}. Kept as defense
            # against any legacy space-form key that predates the migration.
            raw = s.key.replace('mc_sealed_token_', '', 1) if s.provider == 'mc-sealed' else s.key.replace('mc_token_', '')
            raw = raw.upper()
            name = re.sub(r'[^A-Z0-9_]', '_', raw)
            val = safe_decrypt(s.encrypted_value)
            if val:
                lines.append(f'MC_TOKEN_{name}={val}')
        print('\n'.join(sorted(lines)))

asyncio.run(gen())
" 2>/dev/null)

if [ -n "$GENERATED" ]; then
    echo "$GENERATED" > "$ENV_AGENTS"
    echo "  [2/3] Agent tokens generated from the vault ($(echo "$GENERATED" | wc -l | tr -d ' ') Tokens)"
else
    echo "  [2/3] No vault tokens — using existing $ENV_AGENTS"
fi

# 2b. Regenerate docker/.env.shared from the root .env (CLAUDE_CODE_OAUTH_TOKEN,
# GH_TOKEN). Loaded via env_file: in docker-compose.agents.yml — makes
# container recreate fail-safe against missing --env-file flags. See skill
# mc-container-lifecycle.
ENV_SHARED="docker/.env.shared"
if [ -f .env ]; then
    grep -E "^(CLAUDE_CODE_OAUTH_TOKEN|GH_TOKEN|INTERNAL_BOOTSTRAP_SECRET)=" .env > "$ENV_SHARED"
    chmod 600 "$ENV_SHARED"
    echo "  [2b]  Shared agent env regenerated ($(wc -l < "$ENV_SHARED" | tr -d ' ') Vars)"
fi

# 3. Agent containers (need BOTH env files)
echo "  [3/3] Agent containers..."
docker compose -f docker-compose.yml -f docker/docker-compose.agents.yml \
    --env-file .env --env-file docker/.env.agents \
    up -d 2>&1 | grep -E "Started|Running|Error" | sed 's/^/    /'

# 3b. Egress guard drift (ADR-114 §2): recreate it when its image differs
# from the backend's. A no-op while no sealed workload exists.
bash scripts/egress-guard-sync.sh 2>&1 | sed 's/^/  [3b]  /' \
    || echo "  [3b]  egress guard sync failed — the profile-hash check still decides"

# 3. Status
echo ""
echo "=== Status ==="
docker ps --format "  {{.Names}}: {{.Status}}" | sort
echo ""
echo "Done."
