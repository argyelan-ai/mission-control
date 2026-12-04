# docker/mc-claude-agent/Dockerfile
#
# Docker image for Mission Control agents on the Anthropic Claude Code CLI
# (claude-opus-4-7, claude-sonnet-4-6, claude-haiku-4-5). Native binary via
# Anthropic's install.sh — no npm dependency for the CLI itself. Node stays as
# plugin runtime (claude-mem worker-service, playwright mcp, etc.).
#
# See mc-openclaude-agent/ (formerly mc-agent-base) for the openclaude agent (qwen via
# Ollama / LM Studio with a pinned openclaude version).
#
# Auth: CLAUDE_CODE_OAUTH_TOKEN env var (1-year OAuth token, generated via 'claude
# setup-token' on the host). No credential file mount — known
# bug anthropics/claude-code#22066.

# Node pin: >= the Node.js 2026-10-21 security release (see the note in
# docker/mc-agent-base/Dockerfile); guarded by
# backend/tests/test_image_security_floor.py.
FROM node:22.23.4-bookworm-slim

# ca-certificates floor = the eMudhra fix (Oct 2026: the intermediates' keys
# leaked). The apt line below upgrades the package and the build FAILS below
# this version — a stale base image can no longer ship the old bundle, and a
# cached layer only exists if it passed. backend/tests/test_image_security_floor.py
# guards the value per distro.
ARG CA_CERTIFICATES_MIN=20250419~deb12u2
# Base tools (same set as mc-agent-base, but Debian instead of Alpine)
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    python3 \
    bash \
    openssh-client \
    tmux \
    gnupg \
    procps \
    python3-pip \
    pandoc \
    # poppler-utils: the CLIs' `Read` tool renders PDF pages with
    # `pdftoppm`. Without the package every multi-page PDF fails with
    # "pdftoppm is not installed" — and the obvious workaround (macOS
    # `sips`) only renders page 1, so a multi-page document stays
    # unreadable. Noticed 2026-08-19 with the first file attachment in the
    # sessions chat being a PDF: the agent read images immediately, PDFs not at all.
    poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && v="$(dpkg-query -W -f='${Version}' ca-certificates)" \
    && echo "ca-certificates $v (floor ${CA_CERTIFICATES_MIN})" \
    && dpkg --compare-versions "$v" ge "${CA_CERTIFICATES_MIN}"

# Python libraries for Office formats (Word/Excel/PowerPoint). Pure Python,
# ARM-neutral. Anthropic document-skills (pdf/docx/xlsx/pptx) are already
# installed as a plugin and document the usage patterns.
# pandoc additionally for Markdown↔DOCX conversions.
RUN pip install --break-system-packages --no-cache-dir \
    python-docx==1.1.2 \
    openpyxl==3.1.5 \
    python-pptx==1.0.2

# GitHub CLI (for the agent git workflow — gh auth via GH_TOKEN env)
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | gpg --dearmor -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Vercel CLI (deployer only — via build arg)
ARG INSTALL_VERCEL=false
RUN if [ "$INSTALL_VERCEL" = "true" ]; then \
      npm install -g vercel@latest; \
    fi

# Higgsfield CLI (media agent only — via build arg). Credentials are passed through
# via a read-only volume mount from the host path `~/.config/higgsfield/credentials.json`
# (see docker-compose.agents.yml). That way the agent shares the
# OAuth token with the operator on the host — no duplicate logins, automatic
# refresh when the operator logs in again on the host.
ARG INSTALL_HIGGSFIELD=false
RUN if [ "$INSTALL_HIGGSFIELD" = "true" ]; then \
      ARCH="$(dpkg --print-architecture)"; \
      case "$ARCH" in \
        arm64) HF_ARCH="arm64" ;; \
        amd64) HF_ARCH="amd64" ;; \
        *) echo "Unsupported arch $ARCH for higgsfield" && exit 1 ;; \
      esac; \
      HF_VER="0.1.32"; \
      curl -fsSL "https://github.com/higgsfield-ai/cli/releases/download/v${HF_VER}/hf_${HF_VER}_linux_${HF_ARCH}.tar.gz" \
        -o /tmp/hf.tar.gz \
      && cd /tmp && tar -xzf hf.tar.gz \
      && mv /tmp/hf /usr/local/bin/higgsfield \
      && chmod +x /usr/local/bin/higgsfield \
      && rm -f /tmp/hf.tar.gz; \
    fi

# Remotion headless render deps (media agent only — via build arg). ffmpeg for
# encoding, chromium for headless rendering. The template `npm install` runs lazily on the
# first render (see ~/.openclaw/skills/argyelan-viral-shorts/remotion-template).
ARG INSTALL_REMOTION=false
RUN if [ "$INSTALL_REMOTION" = "true" ]; then \
      apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        chromium \
        fonts-liberation \
      && rm -rf /var/lib/apt/lists/*; \
    fi
ENV REMOTION_CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium

# Non-root user with login shell (bash, not sh — Debian has dash as default)
RUN groupadd -r agent && useradd -r -g agent -s /bin/bash -m agent
USER agent
WORKDIR /home/agent

# Claude Code CLI — Anthropic's native installer. Downloads the Linux arm64 or
# Linux amd64 binary to ~/.local/bin/claude, no Node dependency for the CLI
# itself. Version from docker/cli-versions.json (single source of truth);
# scripts/build-agent-images.sh sets the build arg, the default here is only
# the fallback for manual `docker build` calls. install.sh accepts
# [stable|latest|VERSION] as $1.
ARG CLAUDE_VERSION=2.1.308
RUN curl -fsSL https://claude.ai/install.sh | bash -s -- "${CLAUDE_VERSION}"
ENV PATH="/home/agent/.local/bin:${PATH}"
LABEL mc.cli.name="claude" mc.cli.version="${CLAUDE_VERSION}"

# Config dir for claude-code. IMPORTANT: separate from the default ~/.claude, so that
# MC templates (SOUL.md, TOOLS.md, HEARTBEAT.md) do not collide with OAuth credentials.
# OAuth is passed through via env var (CLAUDE_CODE_OAUTH_TOKEN),
# not via file.
ENV CLAUDE_CONFIG_DIR=/home/agent/.claude/
# claude-cli 2.1.x UI is indistinguishable from openclaude by pane heuristic
# (ui-detect.sh) — the image declares its runtime so paste_and_submit routes
# the bracketed-paste end-marker correctly (live pilot finding 2026-07-20).
ENV PANE_UI_OVERRIDE=claude
RUN mkdir -p /home/agent/.claude

# SSH: pre-populate known_hosts for the usual Git hosts + accept-new
RUN mkdir -p /home/agent/.ssh \
    && ssh-keyscan -H github.com gitlab.com bitbucket.org 2>/dev/null \
      >> /home/agent/.ssh/known_hosts \
    && printf 'Host *\n    StrictHostKeyChecking accept-new\n    UserKnownHostsFile /home/agent/.ssh/known_hosts\n' \
      > /home/agent/.ssh/config \
    && chmod 700 /home/agent/.ssh \
    && chmod 600 /home/agent/.ssh/config /home/agent/.ssh/known_hosts

# NO CLAUDE_CODE_USE_OPENAI, NO OPENAI_BASE_URL, NO OPENAI_MODEL —
# claude-code talks directly to the Anthropic API. No Ollama plugin — claude-code
# has built-in web_search + web_fetch via the native tools.

# Poll loop + entrypoint + sigforward + Claude launcher + recycler + recycler-lib + lib/
COPY --chown=agent:agent poll.sh /home/agent/poll.sh
COPY --chown=agent:agent entrypoint.sh /home/agent/entrypoint.sh
COPY --chown=agent:agent sigforward.sh /home/agent/sigforward.sh
COPY --chown=agent:agent start-claude.sh /home/agent/start-claude.sh
COPY --chown=agent:agent recycler-lib.sh /home/agent/recycler-lib.sh
COPY --chown=agent:agent recycler.sh /home/agent/recycler.sh
COPY --chown=agent:agent lib /home/agent/lib
RUN chmod +x /home/agent/poll.sh /home/agent/entrypoint.sh \
      /home/agent/sigforward.sh /home/agent/start-claude.sh /home/agent/recycler.sh \
      /home/agent/recycler-lib.sh /home/agent/lib/*.sh

# `mc` CLI — thin Python client for the agent-scoped API. Populated by
# scripts/build-agent-images.sh before `docker build` (copies the canonical
# source from scripts/mc-cli/). Dockerfile owns install + PATH symlink.
COPY --chown=agent:agent mc-cli /home/agent/.mc-cli
RUN chmod +x /home/agent/.mc-cli/mc \
    && mkdir -p /home/agent/.local/bin \
    && ln -sf /home/agent/.mc-cli/mc /home/agent/.local/bin/mc

# Global git hooks — pre-push guard (same as mc-agent-base, prevents
# "push to a foreign repo", see PR #41 and incident 2026-04-19)
RUN mkdir -p /home/agent/.git-hooks \
    && ln -s /home/agent/lib/mc-pre-push.sh /home/agent/.git-hooks/pre-push

# entrypoint.sh as PID 1 — tmux window 0 = claude interactive, window 1 = poll.sh
CMD ["/home/agent/entrypoint.sh"]
