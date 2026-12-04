# docker/mc-agent-base/Dockerfile
# Node pin: >= the Node.js 2026-10-21 security release (22.23.4 / 24.22.1 /
# 26.12.1 — TLS hostname-verification bypasses, Brotli RCE, CA store without
# the compromised eMudhra intermediates). MCP servers the backend installs
# with npm run with THIS node, so it must not fall below the backend's Node
# major (see backend/Dockerfile). Bump by version tag;
# backend/tests/test_image_security_floor.py guards the floor.
# 22.23.4-alpine = Alpine 3.24 (BusyBox 1.37, musl 1.2.5) and apk's python3
# is 3.14. The CI BusyBox/musl lanes run on this exact image (a test keeps
# them in step) — bump both together.
FROM node:22.23.4-alpine

# Base tools (all agents)
# Always install github-cli — agents that do no git ops
# get it anyway, costs ~15MB and avoids build-arg divergence
# between agent types. Token injection runs centrally via bootstrap +
# entrypoint (gh auth login --with-token); unused agents simply never
# activate the token.
RUN apk add --no-cache \
    git \
    curl \
    python3 \
    py3-pip \
    bash \
    openssh-client \
    tmux \
    github-cli \
    pandoc \
    # poppler-utils: the CLIs' `Read` tool renders PDF pages with
    # `pdftoppm`. Without the package every multi-page PDF fails with
    # "pdftoppm is not installed" — and the obvious workaround (macOS
    # `sips`) only renders page 1, so a multi-page document stays
    # unreadable. Noticed 2026-08-19 with the first PDF attachment in the sessions chat.
    poppler-utils \
    # font-liberation + fontconfig: ONLY needed in the Alpine image and the
    # real trap. poppler-utils alone renders here without aborting,
    # but reports "Couldn't find a font for 'Helvetica'" and delivers EMPTY
    # pages — both pages came out byte-identical at 4342 B. The agent
    # then said, entirely correctly, "page 2 is empty": a silent
    # failure that looks like a content result. With the
    # base fonts: 9195 B and 10453 B, i.e. real text.
    # The Debian images already ship these fonts.
    font-liberation \
    fontconfig

# Python libraries for Office formats (Word/Excel/PowerPoint). Pure Python,
# ARM-neutral. Anthropic document-skills (pdf/docx/xlsx/pptx) are already
# installed as a plugin and document the usage patterns.
RUN pip install --break-system-packages --no-cache-dir \
    python-docx==1.1.2 \
    openpyxl==3.1.5 \
    python-pptx==1.0.2

# Vercel CLI (deployer only — via build arg)
ARG INSTALL_VERCEL=false
RUN if [ "$INSTALL_VERCEL" = "true" ]; then \
    npm install -g vercel@latest; \
    fi

# openclaude — exact version, no auto-update. Version from docker/cli-versions.json
# (single source of truth); scripts/build-agent-images.sh sets the build arg, the
# default here is only the fallback for manual `docker build` calls.
ARG OPENCLAUDE_VERSION=0.7.0
RUN npm install -g @gitlawb/openclaude@${OPENCLAUDE_VERSION}
LABEL mc.cli.name="openclaude" mc.cli.version="${OPENCLAUDE_VERSION}"

# Ollama web search plugin — official openclaude plugin from Ollama.
# Registers the tools `web_search` and `web_fetch` against Ollama Cloud.
# Active when the OLLAMA_API_KEY env var is set (from the secrets vault,
# propagated via docker-compose.agents.yml → agent container).
RUN npm install -g @ollama/openclaw-web-search@0.2.2

# Non-root User
RUN addgroup -S agent && adduser -S -s /bin/sh agent -G agent
USER agent
WORKDIR /home/agent

# Config dir for openclaude (isolated — no personal Claude OAuth)
ENV CLAUDE_CONFIG_DIR=/home/agent/.claude/
RUN mkdir -p /home/agent/.claude

# SSH: pre-populate known_hosts for the usual Git hosts + accept-new
# Prevents the interactive "fingerprint" prompt on the first git clone / ssh.
# accept-new: automatically accept new, unknown hosts (but do NOT
# silently accept when a known key changes — that stays
# an error so that MITM attacks remain detectable).
RUN mkdir -p /home/agent/.ssh \
    && ssh-keyscan -H github.com gitlab.com bitbucket.org 2>/dev/null >> /home/agent/.ssh/known_hosts \
    && printf 'Host *\n    StrictHostKeyChecking accept-new\n    UserKnownHostsFile /home/agent/.ssh/known_hosts\n' > /home/agent/.ssh/config \
    && chmod 700 /home/agent/.ssh \
    && chmod 600 /home/agent/.ssh/config /home/agent/.ssh/known_hosts

# OpenAI routing: deliberately NEITHER an image-baked model default
# (OPENAI_MODEL) NOR an endpoint default (OPENAI_BASE_URL). Both drift
# silently against the actual runtime endpoint (see
# agent_runtime_switch.py, observed: the image stood on glm-5.1:cloud while
# the runtime had long been switched over). Model AND endpoint come
# exclusively from the bootstrap (runtime.model_identifier /
# runtime.endpoint, via /api/v1/internal/bootstrap) or from the
# .claude/.env rendered by docker_agent_sync; entrypoint.sh fails fast
# if either is missing.
#
# The `ENV OPENAI_BASE_URL=https://ollama.com/v1` that used to stand here was
# a leftover of the model cleanup, which only removed OPENAI_MODEL. It was
# harmful twice over: it answered every `docker exec <agent> env` with an
# ollama.com value although the running claude process had long
# pointed correctly at the Spark (misdiagnosis 08.08.), and in the
# failure case it would have been a SILENT fallback to a foreign provider instead
# of a loud refusal to start.
# Runtime declaration for ui-detect.sh (see mc-claude-agent Dockerfile note).
ENV PANE_UI_OVERRIDE=openclaude
ENV CLAUDE_CODE_USE_OPENAI=1

# Copy poll.sh + entrypoint.sh + sigforward.sh + start-claude.sh + recycler.sh + recycler-lib.sh + lib/
COPY --chown=agent:agent poll.sh /home/agent/poll.sh
COPY --chown=agent:agent entrypoint.sh /home/agent/entrypoint.sh
COPY --chown=agent:agent sigforward.sh /home/agent/sigforward.sh
COPY --chown=agent:agent start-claude.sh /home/agent/start-claude.sh
COPY --chown=agent:agent recycler-lib.sh /home/agent/recycler-lib.sh
COPY --chown=agent:agent recycler.sh /home/agent/recycler.sh
COPY --chown=agent:agent lib /home/agent/lib
RUN chmod +x /home/agent/poll.sh /home/agent/entrypoint.sh \
      /home/agent/start-claude.sh /home/agent/recycler.sh \
      /home/agent/recycler-lib.sh /home/agent/lib/*.sh

# `mc` CLI — thin Python client for the agent-scoped API. Populated by
# scripts/build-agent-images.sh before `docker build` (copies scripts/mc-cli/).
COPY --chown=agent:agent mc-cli /home/agent/.mc-cli
RUN chmod +x /home/agent/.mc-cli/mc \
    && mkdir -p /home/agent/.local/bin \
    && ln -sf /home/agent/.mc-cli/mc /home/agent/.local/bin/mc
ENV PATH="/home/agent/.local/bin:${PATH}"

# Global git hooks — pre-push guard prevents "pushed to wrong remote"
# incidents (2026-04-19 FreeCode case). MC writes .mc-expected-remote
# into workspaces at dispatch; the hook reads it and aborts on mismatch.
RUN mkdir -p /home/agent/.git-hooks \
    && ln -s /home/agent/lib/mc-pre-push.sh /home/agent/.git-hooks/pre-push

# entrypoint.sh as PID 1 — starts poll.sh in the tmux window (visible in the browser terminal)
CMD ["/home/agent/entrypoint.sh"]
