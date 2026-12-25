#!/bin/bash
# Set up the local TTS server (Piper, German voice) as a launchd service.
# Idempotent: re-running updates the venv and reloads the service.
#
# The voice file is fetched HERE, once, on purpose. The server never downloads
# anything while it answers.
set -euo pipefail
PORT=${TTS_PORT:-8587}

DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$DIR/.venv"
PLIST_SRC="$DIR/com.mc.tts.plist"
PLIST_DST="$HOME/Library/LaunchAgents/com.mc.tts.plist"
LOG_DIR="$HOME/.mc/logs"
VOICE_DIR="$HOME/.mc/voices"
VOICE="de_DE-thorsten-medium"
BASE="https://huggingface.co/rhasspy/piper-voices/resolve/main/de/de_DE/thorsten/medium"

PY=python3.12
command -v $PY >/dev/null || PY=python3

echo "==> venv + dependencies ($PY)"
[ -d "$VENV" ] || $PY -m venv "$VENV"
"$VENV/bin/pip" -q install --upgrade pip
"$VENV/bin/pip" -q install piper-tts fastapi 'uvicorn[standard]' python-multipart

echo "==> voice file ($VOICE, about 63 MB)"
mkdir -p "$VOICE_DIR"
for f in "$VOICE.onnx" "$VOICE.onnx.json"; do
    [ -s "$VOICE_DIR/$f" ] && continue
    # Only a whole file gets the name: a broken download is fetched again.
    curl -fL --retry 3 -o "$VOICE_DIR/$f.part" "$BASE/$f"
    mv "$VOICE_DIR/$f.part" "$VOICE_DIR/$f"
done

echo "==> launchd service"
mkdir -p "$LOG_DIR"
sed "s|__DIR__|$DIR|g; s|__HOME__|$HOME|g; s|__PORT__|$PORT|g" "$PLIST_SRC" > "$PLIST_DST"
launchctl unload "$PLIST_DST" 2>/dev/null || true
launchctl load "$PLIST_DST"

echo "==> waiting for the voice"
for i in $(seq 1 30); do
    curl -sf http://127.0.0.1:$PORT/health >/dev/null 2>&1 && break
    sleep 2
done
curl -sf http://127.0.0.1:$PORT/health || {
    echo "ERROR: server not healthy, check $LOG_DIR/tts-server.log" >&2
    exit 1
}
echo
echo "==> self-test: speaking one German sentence"
TMP=$(mktemp -d)
SENTENCE='Guten Tag, dies ist ein Test der lokalen Sprachausgabe.'  # lang-de-ok
curl -sf -H 'content-type: application/json' -d "{\"input\":\"$SENTENCE\"}" \
    http://127.0.0.1:$PORT/v1/audio/speech -o "$TMP/test.wav"
BYTES=$(wc -c < "$TMP/test.wav")
file "$TMP/test.wav" | grep -qi 'WAVE' || { echo "ERROR: answer is not a wav file" >&2; exit 1; }
rm -rf "$TMP"
echo "    ok: $BYTES bytes of audio"
echo
echo "OK. Next step: set this in the MC .env and restart the backend and the worker:"
echo "    TTS_BASE_URL=http://host.docker.internal:$PORT/v1"
