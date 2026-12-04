FROM python:3.12-slim

WORKDIR /app

# ca-certificates floor = the eMudhra fix (Oct 2026: the intermediates' keys
# leaked). The apt line below upgrades the package and the build FAILS below
# this version — a stale base image can no longer ship the old bundle, and a
# cached layer only exists if it passed. backend/tests/test_image_security_floor.py
# guards the value per distro.
ARG CA_CERTIFICATES_MIN=20250419+deb13u1
# System deps fuer livekit-agents (audio processing)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && v="$(dpkg-query -W -f='${Version}' ca-certificates)" \
    && echo "ca-certificates $v (floor ${CA_CERTIFICATES_MIN})" \
    && dpkg --compare-versions "$v" ge "${CA_CERTIFICATES_MIN}"

# Build context is the repo root (ADR-061). Install deps first for layer caching.
COPY voice_worker/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# --- ADR-083: GPT-Live transport (regular release on PyPI since 1.8.1) ---
# GPTLiveModel ("feat: add openai gpt-live duplex support", LiveKit-PR #7212)
# was merged on 2026-09-10 and has been a regular release on PyPI since
# livekit-agents / livekit-plugins-openai 1.8.1. Until then this
# Dockerfile installed the two packages via
# `pip install --force-reinstall --no-deps git+...@<PR-SHA>` on top of
# requirements.txt; this hack block was removed without replacement once the
# version pin in requirements.txt (==1.8.1) landed.
#
# The import check below stays as regression protection: on EVERY build it
# proves that GPTLiveModel is really importable on this image.
# See docs/decisions/083-jarvis-gpt-live-transport.md.

# Build-time proof both plugins actually import on this image — fails the
# build loud (not a `|| true` swallow) so a build can never silently ship
# without the GPT-Live plugin (or a broken xai/openai Realtime import) again.
# Review-Fund (10.09.2026): the old preload check
# (`from livekit.plugins import openai, xai`) from before the Dockerfile
# consolidation was dropped, not carried over — restored below alongside the
# GPTLiveModel check.
RUN python -c "from livekit.plugins import openai, xai; print('openai + xai plugins OK')"
RUN python -c "from livekit.plugins.openai.realtime import GPTLiveModel; print('GPTLiveModel import OK')"

# Shared Jarvis package (persona, tools, mc_client) — imported as top-level
# `jarvis_core`. Copied in from the repo root so voice + telegram share one
# source of truth.
COPY jarvis_core/ ./jarvis_core/

# Voice-worker code (main.py etc.).
COPY voice_worker/ ./

CMD ["python", "main.py", "dev"]
