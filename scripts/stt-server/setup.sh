#!/bin/bash
# Set up the local STT server (Whisper on Apple Silicon) as a launchd
# service. Idempotent — re-running updates the venv and reloads the service.
#
# What this gives you: MC transcribes your voice messages ON THIS MACHINE.
# Point MC at it with STT_BASE_URL=http://host.docker.internal:8585/v1 in .env.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$DIR/.venv"
PLIST_SRC="$DIR/com.mc.stt.plist"
PLIST_DST="$HOME/Library/LaunchAgents/com.mc.stt.plist"
LOG_DIR="$HOME/.mc/logs"

# ── Preconditions ─────────────────────────────────────────────────────────
if [ "$(uname -m)" != "arm64" ]; then
    echo "ERROR: MLX needs Apple Silicon (this is $(uname -m))." >&2
    exit 1
fi
if ! command -v ffmpeg >/dev/null; then
    echo "ERROR: ffmpeg missing — install with: brew install ffmpeg" >&2
    exit 1
fi
PY=python3.12
command -v $PY >/dev/null || PY=python3

# ── Venv ──────────────────────────────────────────────────────────────────
echo "==> venv + dependencies ($PY)"
[ -d "$VENV" ] || $PY -m venv "$VENV"
"$VENV/bin/pip" -q install --upgrade pip
"$VENV/bin/pip" -q install mlx-whisper parakeet-mlx fastapi 'uvicorn[standard]' python-multipart

# ── launchd ───────────────────────────────────────────────────────────────
echo "==> launchd service"
mkdir -p "$LOG_DIR"
# The plist template carries __DIR__ placeholders so the repo can live
# anywhere; rendered here with the real path.
# STT_LANGUAGES=de,en ./setup.sh: the languages spoken here, the first one first.
sed "s|__DIR__|$DIR|g; s|__HOME__|$HOME|g; s|__ENGINE__|${STT_ENGINE:-whisper}|g; s|__LANGUAGES__|${STT_LANGUAGES:-}|g" "$PLIST_SRC" > "$PLIST_DST"
launchctl unload "$PLIST_DST" 2>/dev/null || true
launchctl load "$PLIST_DST"

# ── Proof, not vibes: wait for health, then transcribe a real clip ────────
echo "==> waiting for the model (first run downloads ~2 GB) …"
for i in $(seq 1 120); do
    if curl -sf http://127.0.0.1:8585/health >/dev/null 2>&1; then break; fi
    sleep 5
done
curl -sf http://127.0.0.1:8585/health || {
    echo "ERROR: server not healthy — check $LOG_DIR/stt-server.log" >&2
    exit 1
}
echo
echo "==> self-test: synthesising German speech and transcribing it"
TMP=$(mktemp -d)
say -v Anna "Guten Tag, dies ist ein Test der lokalen Transkription." -o "$TMP/test.aiff"  # lang-de-ok
RESULT=$(curl -sf -F "file=@$TMP/test.aiff" -F language=de http://127.0.0.1:8585/v1/audio/transcriptions)
rm -rf "$TMP"
echo "    $RESULT"
echo "$RESULT" | grep -qi "transkription" || {
    echo "WARNING: self-test transcript looks wrong — please check." >&2
    exit 1
}
echo
echo "OK. Next step: set this in the MC .env and restart the backend:"
echo "    STT_BASE_URL=http://host.docker.internal:8585/v1"
