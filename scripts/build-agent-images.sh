#!/usr/bin/env bash
# Build agent docker images.
#
# Syncs shared sources into each agent image's build context:
#   - scripts/mc-cli/                → {ctx}/mc-cli/           (gitignored working copy)
#   - docker/shared/poll.sh          → {ctx}/poll.sh           (gitignored working copy)
#   - docker/shared/recycler-lib.sh  → {ctx}/recycler-lib.sh   (gitignored working copy)
#   - docker/shared/sigforward.sh    → {ctx}/sigforward.sh     (gitignored working copy)
#
# Rationale: Dockerfile COPY paths must be local to the build context, so we
# keep ONE canonical source per shared file (mc-cli/, shared/poll.sh) and
# materialize a copy into each image dir just before `docker build`. This
# eliminated a Drift-Bug: PR #75 landed the Bracketed-Paste End-Marker fix
# only in mc-agent-base/poll.sh, not mc-claude-agent — a regression invisible
# until 8 claude-agents would hang on paste-mode.
#
# Usage:
#   scripts/build-agent-images.sh              # build both images
#   scripts/build-agent-images.sh claude       # only mc-claude-agent
#   scripts/build-agent-images.sh openclaude   # only mc-agent-base (Sparky)
#   scripts/build-agent-images.sh sealed-omp   # the sealed omp place (ADR-110), needs mc-omp-agent
#   scripts/build-agent-images.sh --no-cache   # pass-through to docker

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CLI_SRC="$ROOT/scripts/mc-cli"
SHARED_POLL_SRC="$ROOT/docker/shared/poll.sh"
SHARED_RECYCLER_LIB_SRC="$ROOT/docker/shared/recycler-lib.sh"
VERSIONS_MANIFEST="$ROOT/docker/cli-versions.json"
SHARED_SIGFORWARD_SRC="$ROOT/docker/shared/sigforward.sh"

# Reads docker/cli-versions.json (Single Source of Truth for pinned CLI
# versions) and exports OPENCLAUDE_VERSION / CLAUDE_VERSION / OMP_VERSION /
# OMP_SHA256. Env-var overrides win over the manifest, so callers can still
# do `OMP_VERSION=16.3.0 scripts/build-agent-images.sh omp` without touching
# the file.
read_manifest() {
  local manifest_json
  manifest_json="$(python3 -c '
import json, sys
with open(sys.argv[1]) as f:
    data = json.load(f)
print(data["openclaude"]["version"])
print(data["claude"]["version"])
print(data["omp"]["version"])
print(data["omp"]["sha256"])
print(data.get("kimi", {}).get("version", ""))
print(data.get("kimi", {}).get("sha256", ""))
' "$VERSIONS_MANIFEST")"

  local manifest_openclaude manifest_claude manifest_omp manifest_omp_sha256 manifest_kimi manifest_kimi_sha256
  { read -r manifest_openclaude; read -r manifest_claude; read -r manifest_omp; read -r manifest_omp_sha256; read -r manifest_kimi; read -r manifest_kimi_sha256; } <<<"$manifest_json"

  OPENCLAUDE_VERSION="${OPENCLAUDE_VERSION:-$manifest_openclaude}"
  CLAUDE_VERSION="${CLAUDE_VERSION:-$manifest_claude}"
  OMP_VERSION="${OMP_VERSION:-$manifest_omp}"
  OMP_SHA256="${OMP_SHA256:-$manifest_omp_sha256}"
  KIMI_VERSION="${KIMI_VERSION:-$manifest_kimi}"
  KIMI_SHA256="${KIMI_SHA256:-$manifest_kimi_sha256}"
}

read_manifest

# Disk-space preflight (docker/shared/disk-preflight.sh). Sourced because
# this script is the only way to build the agent images — and because
# auto-rebuild-agents-on-drift.sh and cli-bridge.py end up here transitively:
# one preflight here covers all three.
#
# MC_ENV_FILE points to $ROOT/.env: the script may run from any directory,
# but the .env lives at the repo root. Without this the lib would read the
# .env of the calling directory and not find the threshold.
MC_ENV_FILE="${MC_ENV_FILE:-$ROOT/.env}"
export MC_ENV_FILE
. "$ROOT/docker/shared/disk-preflight.sh"
mc_disk_preflight

WHICH="both"
DOCKER_ARGS=()
SYNC_ONLY=0
for arg in "$@"; do
  case "$arg" in
    claude|openclaude|omp|mc-omp-agent|kimi|mc-kimi-agent|sealed-omp|mc-sealed-omp|both|all) WHICH="$arg" ;;
    --sync-only) SYNC_ONLY=1 ;;   # CI: materialize shared sources, no build
    -*|--*) DOCKER_ARGS+=("$arg") ;;
    *) echo "Unknown argument: $arg" >&2; exit 1 ;;
  esac
done

# The compose renderer emits prefixed image names (MC_AGENT_IMAGE_PREFIX,
# default ghcr.io/argyelan-ai/ since v0.2.0). Tag
# every local build under the prefixed name+tag too — a locally built image
# then always shadows the registry pull. Both variables must mirror the
# renderer (compose_renderer.py) or local builds stop shadowing pulls.
IMAGE_PREFIX="${MC_AGENT_IMAGE_PREFIX-ghcr.io/argyelan-ai/}"
# The tag also falls back to .env: install.sh pins MC_AGENT_IMAGE_TAG to the
# installed release (e.g. 0.2.0), and the backend — hence the renderer — reads
# it from there. Without this fallback a local build would land on :latest
# and never shadow the pinned image the compose file actually asks for.
# No .env is normal (CI release builds, a fresh clone): then no pin, no error.
# Under `set -euo pipefail` a failing sed would end the script with exit 2.
IMAGE_TAG="${MC_AGENT_IMAGE_TAG:-}"
if [ -z "$IMAGE_TAG" ] && [ -f "$MC_ENV_FILE" ]; then
  IMAGE_TAG="$(sed -n 's/^MC_AGENT_IMAGE_TAG=//p' "$MC_ENV_FILE" | tail -n 1)"
fi
IMAGE_TAG="${IMAGE_TAG:-latest}"

tag_prefixed() {
  local tag="$1"
  local name="${tag%%:*}"
  if [ -n "$IMAGE_PREFIX" ] || [ "$IMAGE_TAG" != "latest" ]; then
    docker tag "$tag" "${IMAGE_PREFIX}${name}:${IMAGE_TAG}"
    echo "→ Tagged ${IMAGE_PREFIX}${name}:${IMAGE_TAG}"
  fi
}

sync_cli_into() {
  local dst="$1/mc-cli"
  rm -rf "$dst"
  mkdir -p "$dst"
  # Copy contents of mc-cli/, not the dir itself, so Dockerfile can COPY ./mc-cli
  cp -R "$CLI_SRC/." "$dst/"
  # Strip pyc / __pycache__ to keep the build context lean
  find "$dst" -type d -name __pycache__ -prune -exec rm -rf {} +
  find "$dst" -type f -name '*.pyc' -delete
}

sync_poll_into() {
  local dst="$1/poll.sh"
  cp "$SHARED_POLL_SRC" "$dst"
  chmod +x "$dst"
}

sync_recycler_lib_into() {
  local dst="$1/recycler-lib.sh"
  cp "$SHARED_RECYCLER_LIB_SRC" "$dst"
  # recycler-lib.sh is sourced (not executed), so the chmod is optional —
  # but keep it consistent with poll.sh.
  chmod +x "$dst"
}

sync_guards_into() {
  # tools/guards (lesson guards) for the omp guard hook — scripts and the shared
  # parser (hookparse.py: without it the hooks fail open), no fixtures or tests.
  local dst="$1/guards"
  rm -rf "$dst"
  mkdir -p "$dst"
  cp "$ROOT"/tools/guards/*.sh "$ROOT"/tools/guards/*.py "$dst/"
  chmod +x "$dst"/*.sh
}

sync_sigforward_into() {
  local dst="$1/sigforward.sh"
  cp "$SHARED_SIGFORWARD_SRC" "$dst"
  # Sourced (not executed) by every PID-1 entrypoint — chmod for parity
  # with poll.sh / recycler-lib.sh.
  chmod +x "$dst"
}

build_image() {
  local tag="$1" ctx="$2"
  shift 2
  local version_args=("$@")
  echo "→ Syncing mc-cli into $ctx"
  sync_cli_into "$ctx"
  echo "→ Syncing shared poll.sh into $ctx"
  sync_poll_into "$ctx"
  echo "→ Syncing shared recycler-lib.sh into $ctx"
  sync_recycler_lib_into "$ctx"
  echo "→ Syncing shared sigforward.sh into $ctx"
  sync_sigforward_into "$ctx"
  echo "→ Building $tag from $ctx"
  docker build "${version_args[@]}" "${DOCKER_ARGS[@]+"${DOCKER_ARGS[@]}"}" -t "$tag" "$ctx"
  tag_prefixed "$tag"
}

# kimi image: tmux+poll.sh harness like claude/openclaude, but WITHOUT the
# recycler (claude-mem-specific) — poll.sh + mc-cli are materialised,
# recycler-lib.sh is not needed by the kimi Dockerfile.
build_image_kimi() {
  local tag="$1" ctx="$2"
  shift 2
  local version_args=("$@")
  echo "→ Syncing mc-cli into $ctx"
  sync_cli_into "$ctx"
  echo "→ Syncing shared poll.sh into $ctx"
  sync_poll_into "$ctx"
  echo "→ Syncing shared sigforward.sh into $ctx"
  sync_sigforward_into "$ctx"
  echo "→ Building $tag from $ctx"
  docker build "${version_args[@]}" "${DOCKER_ARGS[@]+"${DOCKER_ARGS[@]}"}" -t "$tag" "$ctx"
  tag_prefixed "$tag"
}

# omp image (ADR-045): a headless bridge, no poll.sh / recycler-lib.sh — it ships
# its own bridge.py + omp-recycler.sh. Only the mc CLI is materialised, so the
# `mc ack|finish|blocked` contract is byte-identical to the rest of the fleet.
build_image_omp() {
  local tag="$1" ctx="$2"
  shift 2
  local version_args=("$@")
  echo "→ Syncing mc-cli into $ctx"
  sync_cli_into "$ctx"
  echo "→ Syncing shared sigforward.sh into $ctx"
  sync_sigforward_into "$ctx"
  echo "→ Syncing tools/guards into $ctx"
  sync_guards_into "$ctx"
  echo "→ Building $tag from $ctx"
  docker build "${version_args[@]}" "${DOCKER_ARGS[@]+"${DOCKER_ARGS[@]}"}" -t "$tag" "$ctx"
  tag_prefixed "$tag"
}

# The sealed omp place (ADR-110 PR 5): FROM the omp image above, plus the
# seal files. Named build contexts instead of copies: the profile, vectors and
# catalog come from the guard's own package, mc-mcp from scripts/, the bridge
# files from docker/omp-bridge — nothing is materialised into the tree.
# Not part of `all`: only an operator who runs a sealed place builds it.
build_image_sealed_omp() {
  local tag="$1"
  if ! docker image inspect mc-omp-agent:latest >/dev/null 2>&1; then
    echo "✗ mc-omp-agent:latest is missing — build it first: $0 omp" >&2
    exit 1
  fi
  echo "→ Building $tag from docker/mc-sealed/omp"
  docker build "${DOCKER_ARGS[@]+"${DOCKER_ARGS[@]}"}" \
    -f "$ROOT/docker/mc-sealed/omp/Dockerfile" \
    --build-context "sealed=$ROOT/docker/mc-sealed" \
    --build-context "egress=$ROOT/backend/app/egress_proxy" \
    --build-context "bridge=$ROOT/docker/omp-bridge" \
    --build-context "scripts=$ROOT/scripts" \
    -t "$tag" "$ROOT/docker/mc-sealed/omp"
  tag_prefixed "$tag"
}

if [ "$SYNC_ONLY" = "1" ]; then
  sync_cli_into "$ROOT/docker/mc-claude-agent"
  sync_poll_into "$ROOT/docker/mc-claude-agent"
  sync_recycler_lib_into "$ROOT/docker/mc-claude-agent"
  sync_sigforward_into "$ROOT/docker/mc-claude-agent"
  sync_cli_into "$ROOT/docker/mc-agent-base"
  sync_poll_into "$ROOT/docker/mc-agent-base"
  sync_recycler_lib_into "$ROOT/docker/mc-agent-base"
  sync_sigforward_into "$ROOT/docker/mc-agent-base"
  echo "✓ Shared sources materialized (sync-only)."
  exit 0
fi
case "$WHICH" in
  claude)
    build_image mc-claude-agent:latest "$ROOT/docker/mc-claude-agent" --build-arg "CLAUDE_VERSION=$CLAUDE_VERSION"
    ;;
  openclaude)
    build_image mc-agent-base:latest "$ROOT/docker/mc-agent-base" --build-arg "OPENCLAUDE_VERSION=$OPENCLAUDE_VERSION"
    ;;
  omp|mc-omp-agent)
    build_image_omp mc-omp-agent:latest "$ROOT/docker/omp-bridge" --build-arg "OMP_VERSION=$OMP_VERSION" --build-arg "OMP_SHA256=$OMP_SHA256"
    ;;
  kimi|mc-kimi-agent)
    build_image_kimi mc-kimi-agent:latest "$ROOT/docker/mc-kimi-agent" --build-arg "KIMI_VERSION=$KIMI_VERSION" --build-arg "KIMI_SHA256=$KIMI_SHA256"
    ;;
  sealed-omp|mc-sealed-omp)
    build_image_sealed_omp mc-sealed-omp:latest
    ;;
  both)
    build_image mc-claude-agent:latest "$ROOT/docker/mc-claude-agent" --build-arg "CLAUDE_VERSION=$CLAUDE_VERSION"
    build_image mc-agent-base:latest "$ROOT/docker/mc-agent-base" --build-arg "OPENCLAUDE_VERSION=$OPENCLAUDE_VERSION"
    ;;
  all)
    build_image mc-claude-agent:latest "$ROOT/docker/mc-claude-agent" --build-arg "CLAUDE_VERSION=$CLAUDE_VERSION"
    build_image mc-agent-base:latest "$ROOT/docker/mc-agent-base" --build-arg "OPENCLAUDE_VERSION=$OPENCLAUDE_VERSION"
    build_image_omp mc-omp-agent:latest "$ROOT/docker/omp-bridge" --build-arg "OMP_VERSION=$OMP_VERSION" --build-arg "OMP_SHA256=$OMP_SHA256"
    build_image_kimi mc-kimi-agent:latest "$ROOT/docker/mc-kimi-agent" --build-arg "KIMI_VERSION=$KIMI_VERSION" --build-arg "KIMI_SHA256=$KIMI_SHA256"
    ;;
esac

# Cache cleanup after a successful build. `set -euo pipefail` above: a
# failed `docker build` aborts earlier, so a failure never reaches this
# line (and the layer cache stays for the retry).
# --sync-only (above, exit 0) only materializes sources and builds nothing —
# a prune there would be a cache wipe without a build, exactly the behavior
# the header rationale rules out.
mc_build_cache_cleanup

echo "✓ Done."
