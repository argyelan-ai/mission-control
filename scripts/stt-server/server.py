#!/usr/bin/env python3
"""Local STT server — the operator's voice never leaves the machine.

An OpenAI-compatible `/v1/audio/transcriptions` endpoint around a speech model
running on Apple Silicon via MLX. MC's transcription speaks exactly this
protocol, so pointing `STT_BASE_URL` here is the whole integration — no MC
code knows or cares which model answers.

Engines (`STT_ENGINE`), one loaded at a time:

* `whisper` (what setup.sh installs): Whisper large-v3-turbo. The language can be SET: the
  `language` field of a request, else the best of `STT_LANGUAGES`.
* `parakeet`: Parakeet TDT 0.6B v3. Faster, but it only guesses the language
  among 25 and cannot be told: with an accent, German came out in Cyrillic.

Runs on the HOST (launchd, see com.mc.stt.plist), not in Docker: MLX needs
Metal, and the Docker VM's RAM budget must not carry models. The backend
container reaches it via host.docker.internal.

Setup + operation: see setup.sh / README.md in this directory.
"""
from __future__ import annotations

import io
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("mc.stt-server")

MODELS = {
    "whisper": "mlx-community/whisper-large-v3-turbo",
    "parakeet": "mlx-community/parakeet-tdt-0.6b-v3",
}
#: setup.sh always writes the engine into the service (whisper). Without one this
#: is a service set up before there was a choice: its venv has parakeet only.
ENGINE = os.environ.get("STT_ENGINE", "parakeet").strip().lower()
MODEL_ID = MODELS.get(ENGINE, "")
#: The languages spoken here, the most likely one first ("de,en"). Without a
#: language in the request only these are considered. Empty: any language.
LANGUAGES = [x.strip().lower() for x in os.environ.get("STT_LANGUAGES", "").split(",") if x.strip()]
#: Another language than the first needs this many times its probability: with
#: a strong accent the model wavers, and the first is what is mostly spoken.
FIRST_LANGUAGE_BONUS = 4.0
PORT = 8585
# Longest recording accepted, measured on the converted audio (16 kHz mono
# 16-bit = 32000 bytes per second), so it holds for every input format.
MAX_SECONDS = int(os.environ.get("STT_MAX_SECONDS", "600"))

app = FastAPI(title="MC local STT", docs_url=None, redoc_url=None)
_model = None


def _load_model():
    global _model
    if _model is None:
        logger.info("loading %s (first run downloads it) …", MODEL_ID)
        t0 = time.monotonic()
        if ENGINE == "parakeet":
            from parakeet_mlx import from_pretrained

            _model = from_pretrained(MODEL_ID)
        elif ENGINE == "whisper":
            import mlx.core as mx
            from mlx_whisper.transcribe import ModelHolder

            _model = ModelHolder.get_model(MODEL_ID, mx.float16)
        else:
            raise SystemExit(f"STT_ENGINE={ENGINE!r} is unknown, use one of {sorted(MODELS)}")
        logger.info("model ready in %.1fs", time.monotonic() - t0)
    return _model


def nobody_speaks(samples) -> bool:
    """Silence or steady noise (16 kHz floats in -1..1). Whisper answers such
    a recording with an invented phrase ("Thank you."), so it is not asked.
    Speech is loud and quiet in turns; a fan or a silent room is not."""
    import numpy as np

    frame = 480  # 30 ms
    n = len(samples) // frame
    if n < 4:
        return True
    power = np.mean(np.square(np.asarray(samples[: n * frame], dtype="float64").reshape(n, frame)), axis=1)
    level = 10 * np.log10(power + 1e-12)
    loud, quiet = np.percentile(level, 95), np.percentile(level, 10)
    return bool(loud < -60 or loud - quiet < 5)


def choose_language(probabilities: dict[str, float], languages: list[str]) -> str | None:
    """The language of a recording among those spoken here; the first one
    unless another is clearly ahead. ``None``: let the model guess."""
    known = [x for x in languages if x in probabilities]
    if not known:
        return None
    best = max(known, key=probabilities.__getitem__)
    return best if probabilities[best] > FIRST_LANGUAGE_BONUS * probabilities[known[0]] else known[0]


def _whisper(wav: Path, language: str | None) -> str:
    import mlx.core as mx
    import mlx_whisper
    from mlx_whisper import audio as wa
    from mlx_whisper.tokenizer import LANGUAGES as SPOKEN

    model = _load_model()
    samples = wa.load_audio(str(wav))
    if nobody_speaks(samples):
        return ""
    if language not in SPOKEN:
        language = LANGUAGES[0] if len(LANGUAGES) == 1 else None
    if language is None and LANGUAGES:
        mel = wa.log_mel_spectrogram(samples, n_mels=model.dims.n_mels, padding=wa.N_SAMPLES)
        first = wa.pad_or_trim(mel, wa.N_FRAMES, axis=-2).astype(mx.float16)
        language = choose_language(model.detect_language(first)[1], LANGUAGES)
    # Each window on its own: carried-over text makes Whisper repeat itself.
    return mlx_whisper.transcribe(
        samples, path_or_hf_repo=MODEL_ID, language=language, condition_on_previous_text=False
    )["text"]


def _transcribe(wav: Path, language: str | None) -> str:
    if ENGINE == "whisper":
        return _whisper(wav, language).strip()
    return (_load_model().transcribe(str(wav)).text or "").strip()


def _to_wav(data: bytes, suffix: str) -> Path:
    """Any container Slack/Telegram sends (m4a, ogg, mp4) -> 16 kHz mono wav.

    The engines want a file path and standard PCM. ffmpeg (Homebrew) does
    the conversion; afconvert would cover m4a but not ogg/opus, so one tool
    for everything wins.
    """
    src = tempfile.NamedTemporaryFile(suffix=suffix or ".bin", delete=False)
    src.write(data)
    src.close()
    # Never derive the target from the source name: a .wav upload would be
    # converted onto itself and then deleted.
    dst = Path(src.name + ".out.wav")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", src.name,
             "-ar", "16000", "-ac", "1", str(dst)],
            check=True, timeout=120,
        )
    finally:
        Path(src.name).unlink(missing_ok=True)
    return dst


@app.get("/health")
async def health():
    return {"ok": True, "model": MODEL_ID, "loaded": _model is not None}


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...), model: str = Form(""), language: str = Form("")
):
    """OpenAI-shape: multipart file in, ``{"text": …}`` out.

    Errors come back as JSON with a 500 — the MC side treats any failure as
    "no transcript" and tells the operator in the channel, so the contract
    here is only: never hang, never return half an answer as success.
    """
    data = await file.read()
    if not data:
        return JSONResponse({"error": "empty file"}, status_code=400)

    wav = None
    try:
        suffix = Path(file.filename or "audio.bin").suffix
        wav = _to_wav(data, suffix)
        if (wav.stat().st_size - 44) / 32000 > MAX_SECONDS:
            return JSONResponse({"error": "too long"}, status_code=413)
        text = _transcribe(wav, language.strip().lower().split("-")[0] or None)
        logger.info("transcribed %dKB (%s) -> %d chars", len(data) // 1024,
                    file.filename, len(text))
        return {"text": text}
    except subprocess.CalledProcessError:
        # ffmpeg could not read it: the recording is the problem, not us.
        return JSONResponse({"error": "unreadable"}, status_code=400)
    except Exception as e:  # noqa: BLE001 — one bad clip must not kill the server
        logger.exception("transcription failed")
        return JSONResponse({"error": type(e).__name__}, status_code=500)
    finally:
        if wav is not None:
            wav.unlink(missing_ok=True)


if __name__ == "__main__":
    import uvicorn

    _load_model()  # fail fast at startup, not on the first voice message
    uvicorn.run(app, host="127.0.0.1", port=PORT)
