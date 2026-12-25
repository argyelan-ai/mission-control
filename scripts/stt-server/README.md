# Local STT server — voice messages transcribed on your own machine

MC transcribes operator voice messages (Slack, Telegram) through one shared
chain. By default that chain uses the OpenAI cloud; with this server it runs
**locally** — your voice never leaves the machine, and no OpenAI key is needed.

- **Model**: [Whisper large-v3-turbo](https://huggingface.co/mlx-community/whisper-large-v3-turbo)
  via MLX, about 2 GB RAM, about 1 s for a sentence. It can be told the
  language: the chat's dictation setting (German / English) reaches it, and
  `STT_LANGUAGES=de,en` limits what "Automatic" may choose (the first one is
  preferred; empty means any language).
- **Other engine**: `STT_ENGINE=parakeet` (Parakeet TDT 0.6B v3, faster). It
  guesses among 25 languages and cannot be told: with an accent, German came
  out in Cyrillic letters.
- **Silence** gives an empty text: Whisper would invent a phrase.
- **Protocol**: OpenAI-compatible `POST /v1/audio/transcriptions` on port
  `8585`, bound to `127.0.0.1` (not exposed on LAN/Tailscale). The backend
  container reaches it as `host.docker.internal`.
- **Why on the host, not in Docker**: MLX needs Metal, and the Docker VM's
  RAM budget is deliberately small. Runs via launchd like the other host
  services.

## Requirements

- Apple Silicon Mac, Python 3.12
- `brew install ffmpeg` (converts m4a/ogg/mp4 → wav for the model)

## Setup

```bash
STT_LANGUAGES=de,en ./setup.sh     # the languages spoken here, the first one first
```

Idempotent. Creates the venv, installs deps, registers + starts the launchd
service `com.mc.stt`, waits for the model (first run downloads ~2 GB), then
runs a **self-test**: synthesises a German sentence with `say` and checks the
server transcribes it.

Then point MC at it — in the MC `.env`:

```
STT_BASE_URL=http://host.docker.internal:8585/v1
```

and restart the backend (`docker compose -p mission-control up -d backend`).
Optionally `STT_MODEL=<name>` — the server ignores it (it serves one model),
but some other OpenAI-compatible servers require it.

To go back to the cloud for channel voice notes: set `STT_PROVIDER=cloud`
(or remove `STT_BASE_URL`), restart the backend. The chat microphone never
uses the cloud; it asks this service only.

Recordings longer than `STT_MAX_SECONDS` (default 600) are refused with a 413,
measured after the conversion, so it holds for every format.

## Operations

```bash
curl http://127.0.0.1:8585/health          # {"ok": true, ...}
tail -f ~/.mc/logs/stt-server.log          # logs
launchctl unload ~/Library/LaunchAgents/com.mc.stt.plist   # stop
launchctl load ~/Library/LaunchAgents/com.mc.stt.plist     # start
```

Swapping the engine: run `STT_ENGINE=parakeet ./setup.sh`. Nothing on the MC
side changes.
