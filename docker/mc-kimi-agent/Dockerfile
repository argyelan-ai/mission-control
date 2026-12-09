# docker/mc-kimi-agent/Dockerfile
#
# Docker image for Mission Control agents on the Kimi Code CLI (Moonshot AI,
# binary `kimi`, model K3 via Kimi subscription OAuth). Fourth harness next to
# claude / openclaude / omp.
#
# Binary: self-contained single binary (embedded Node) from
# code.kimi.com — NOT an npm package, no Node needed in the image. The download is
# pinned against the sha256 from the official release manifest
# (code.kimi.com/kimi-code/binaries/<ver>/manifest.json, key linux-arm64)
# — same pattern as docker/omp-bridge.
#
# Auth: Kimi has NO long-lived token (only OAuth with refresh ROTATION —
# a copied credentials file dies as soon as another device refreshes;
# spike 2026-07-24). Therefore every agent gets its OWN login:
# ~/.mc/agents/<slug>/kimi-config is mounted rw to /home/agent/.kimi-code
# (KIMI_CODE_HOME) and persists credentials/ across recreates.
# First provisioning: run `/login` (device code) once in the sessions terminal.

FROM debian:bookworm-slim

# ca-certificates floor = the eMudhra fix (Oct 2026: the intermediates' keys
# leaked). The apt line below upgrades the package and the build FAILS below
# this version — a stale base image can no longer ship the old bundle, and a
# cached layer only exists if it passed. backend/tests/test_image_security_floor.py
# guards the value per distro.
ARG CA_CERTIFICATES_MIN=20250419~deb12u2
# Base tools (same set as mc-claude-agent, minus the Node/Office stack)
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

# GitHub CLI (for the agent git workflow — gh auth via GH_TOKEN env)
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | gpg --dearmor -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Kimi Code CLI — pinned release binary, sha256-verified.
# Version + checksum come from docker/cli-versions.json via
# scripts/build-agent-images.sh; the defaults here are only a fallback for
# manual `docker build` calls.
ARG KIMI_VERSION=0.29.1
ARG KIMI_SHA256=c2bdbced6becf516e270cea11a3ee7b54c789cbdfe15bd70797f05bd5f943ef0
RUN curl -fsSL \
      "https://code.kimi.com/kimi-code/binaries/${KIMI_VERSION}/kimi-code-linux-arm64" \
      -o /usr/local/bin/kimi \
    && echo "${KIMI_SHA256}  /usr/local/bin/kimi" | sha256sum -c - \
    && chmod +x /usr/local/bin/kimi \
    && /usr/local/bin/kimi --version
LABEL mc.cli.name="kimi" mc.cli.version="${KIMI_VERSION}"

# eMudhra CA compromise (Oct 2026): the kimi binary embeds its own Node
# (v24.15.0 in 0.29.1 and still in 2.3.0, the newest release on 2026-10-22),
# and that Node's built-in root store still trusts the compromised emSign
# chain. No fixed kimi release exists yet. --use-openssl-ca makes the embedded
# Node verify against the system bundle instead — the ca-certificates floor
# above, which no longer contains the bad chain. Measured: both eMudhra test
# hosts fail, api.kimi.com / auth.kimi.com / code.kimi.com still connect.
# Drop this once a kimi release ships Node >= 24.22.1.
# backend/tests/test_image_security_floor.py guards it.
ENV NODE_OPTIONS=--use-openssl-ca

# Non-root user with login shell
RUN groupadd -r agent && useradd -r -g agent -s /bin/bash -m agent
USER agent
WORKDIR /home/agent

# KIMI_CODE_HOME: separate from the default path, mounted rw per agent
# (~/.mc/agents/<slug>/kimi-config) — credentials/ + config.toml persist
# across container recreates. The binary deliberately lives in /usr/local/bin and
# NOT under ~/.kimi-code/bin, so that the mount does not hide it.
ENV KIMI_CODE_HOME=/home/agent/.kimi-code
RUN mkdir -p /home/agent/.kimi-code /home/agent/.claude

# The kimi TUI renders box glyphs like claude <=2.0 — the pane heuristic
# does recognise kimi by the `context: N% (x/1M)` status line, but the image
# knows its runtime for certain: the override wins (see docs/adapters.md).
ENV PANE_UI_OVERRIDE=kimi

# SSH: pre-populate known_hosts for the usual Git hosts + accept-new
RUN mkdir -p /home/agent/.ssh \
    && ssh-keyscan -H github.com gitlab.com bitbucket.org 2>/dev/null \
      >> /home/agent/.ssh/known_hosts \
    && printf 'Host *\n    StrictHostKeyChecking accept-new\n    UserKnownHostsFile /home/agent/.ssh/known_hosts\n' \
      > /home/agent/.ssh/config \
    && chmod 700 /home/agent/.ssh \
    && chmod 600 /home/agent/.ssh/config /home/agent/.ssh/known_hosts

# Poll loop + entrypoint + sigforward + Kimi launcher + lib/
# (no recycler.sh — the Claude process recycler is claude-mem specific;
# kimi gets session hygiene via poll.sh session resets)
COPY --chown=agent:agent poll.sh /home/agent/poll.sh
COPY --chown=agent:agent entrypoint.sh /home/agent/entrypoint.sh
COPY --chown=agent:agent sigforward.sh /home/agent/sigforward.sh
COPY --chown=agent:agent start-kimi.sh /home/agent/start-kimi.sh
COPY --chown=agent:agent lib /home/agent/lib
RUN chmod +x /home/agent/poll.sh /home/agent/entrypoint.sh \
      /home/agent/sigforward.sh /home/agent/start-kimi.sh /home/agent/lib/*.sh

# `mc` CLI — thin Python client for the agent-scoped API. Populated by
# scripts/build-agent-images.sh before `docker build`.
COPY --chown=agent:agent mc-cli /home/agent/.mc-cli
RUN chmod +x /home/agent/.mc-cli/mc \
    && mkdir -p /home/agent/.local/bin \
    && ln -sf /home/agent/.mc-cli/mc /home/agent/.local/bin/mc
ENV PATH="/home/agent/.local/bin:${PATH}"

# Global git hooks — pre-push guard (see PR #41 / incident 2026-04-19)
RUN mkdir -p /home/agent/.git-hooks \
    && ln -s /home/agent/lib/mc-pre-push.sh /home/agent/.git-hooks/pre-push

# entrypoint.sh as PID 1 — tmux window 0 = kimi interactive, window 1 = poll.sh
CMD ["/home/agent/entrypoint.sh"]
